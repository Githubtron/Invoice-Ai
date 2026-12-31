"""Evaluate InvoiceAI Scan Bill extraction paths against ground-truth bill datasets.

Usage:
    python eval_scan.py                  # runs both Vision LLM (if configured) and Tesseract fallback
    python eval_scan.py --fallback-only  # skips cloud Vision LLM calls
    python eval_scan.py --llm-only       # skips local Tesseract fallback calls
    python eval_scan.py --threshold 0.85 # override auto-create confidence threshold
"""

import argparse
import json
import re
import sys
import time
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
from app.services.scan_automation import evaluate_auto_create

SAMPLES_ROOT = ROOT / "tests" / "scan_samples"
BASELINE_PATH = SAMPLES_ROOT / "baseline_phase1.json"
THRESHOLDS = (0.70, 0.75, 0.80, 0.85, 0.90, 0.95)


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
        return True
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


def _score_record(
    pred: dict[str, Any],
    gt: dict[str, Any],
    *,
    result_obj: BillExtractionResult | None = None,
    threshold: float = 0.80,
) -> dict[str, Any]:
    it_hit, it_tot = _line_item_score(pred.get("items", []), gt.get("items", []))
    party_ok = _match_party(pred.get("party_name", ""), gt.get("party_name", ""))
    date_ok = _match_date(pred.get("issue_date", ""), gt.get("issue_date", ""))
    total_ok = _match_total(pred.get("total"), gt.get("total"))
    all_items_ok = it_hit == it_tot
    is_fully_correct = party_ok and date_ok and total_ok and all_items_ok

    auto_created = False
    if result_obj is not None:
        auto_created, _, _ = evaluate_auto_create(result_obj, threshold=threshold)
    wrong_auto = auto_created and (not is_fully_correct)

    return {
        "party_name": party_ok,
        "gstin_applicable": bool(gt.get("gstin")),
        "gstin": _match_gstin(pred.get("gstin", ""), gt.get("gstin", "")),
        "invoice_number": _match_inv_num(pred.get("bill_number", ""), gt.get("invoice_number", "")),
        "issue_date": date_ok,
        "total": total_ok,
        "items_matched": it_hit,
        "items_total": it_tot,
        "is_fully_correct": is_fully_correct,
        "totals_reconciled": bool(pred.get("totals_reconciled", False)),
        "auto_created": auto_created,
        "wrong_auto_create": wrong_auto,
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
    auto_n = sum(s["auto_created"] for s in scores)
    wrong_auto_n = sum(s["wrong_auto_create"] for s in scores)
    return {
        "n": n,
        "party_name": (sum(s["party_name"] for s in scores), n),
        "gstin": (sum(s["gstin"] for s in gstin_scores), len(gstin_scores)),
        "invoice_number": (sum(s["invoice_number"] for s in scores), n),
        "issue_date": (sum(s["issue_date"] for s in scores), n),
        "line_items": (it_matched, it_total),
        "total": (sum(s["total"] for s in scores), n),
        "totals_reconciled": (sum(s["totals_reconciled"] for s in scores), n),
        "auto_create_rate": (auto_n, n),
        "wrong_auto_create_rate": (wrong_auto_n, n),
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
            "gstin": "",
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
        "subtotal": res.subtotal,
        "tax": res.tax,
        "discount": res.discount,
        "total": res.total,
        "items": [
            {"description": it.description, "qty": it.qty, "rate": it.rate, "amount": it.amount, "confidence": it.confidence}
            for it in res.line_items
        ],
        "field_confidence": res.field_confidence,
        "totals_reconciled": res.totals_reconciled,
        "totals_mismatch_note": res.totals_mismatch_note,
        "latency_ms": res.latency_ms,
        "error": None,
        "model_used": res.model_used,
    }


def _print_threshold_tuning(label: str, items: list[tuple[BillExtractionResult | None, dict[str, Any]]]) -> None:
    if not items:
        return
    print(f"\n### Confidence Threshold Tuning — {label} ({len(items)} bills)\n")
    print("| Threshold | Auto-Created | Wrong Auto-Creates | Sent to Review |")
    print("|---:|---:|---:|---:|")
    n = len(items)
    for t in THRESHOLDS:
        auto_c = 0
        wrong_c = 0
        for res_obj, sc in items:
            if res_obj is None:
                continue
            can_auto, _, _ = evaluate_auto_create(res_obj, threshold=t)
            if can_auto:
                auto_c += 1
                if not sc["is_fully_correct"]:
                    wrong_c += 1
        review_c = n - auto_c
        print(
            f"| {t:.2f} | {auto_c}/{n} ({auto_c / n * 100:.1f}%) "
            f"| {wrong_c}/{n} ({wrong_c / n * 100:.1f}%) "
            f"| {review_c}/{n} ({review_c / n * 100:.1f}%) |"
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fallback-only", action="store_true")
    parser.add_argument("--llm-only", action="store_true")
    parser.add_argument("--synthetic-only", action="store_true")
    parser.add_argument("--delay", type=float, default=None, help="Seconds to pause between live Vision LLM calls")
    parser.add_argument("--threshold", type=float, default=0.80)
    args = parser.parse_args()

    samples = _load_samples()
    if args.synthetic_only:
        samples = [s for s in samples if s[0] == "synthetic"]
    if not samples:
        print("No sample bills found under tests/scan_samples/.")
        return

    delay_s = args.delay if args.delay is not None else (8.0 if len(samples) > 8 else 4.0)

    real_count = sum(1 for s, _, _ in samples if s == "real")
    print(f"Discovered {len(samples)} sample bills ({len(samples) - real_count} synthetic, {real_count} real):")
    for subset, fp, gt in samples:
        print(f"  - [{subset}] {fp.name}: {gt.get('type', '')}")
    if real_count == 0:
        print("  (No real bills found in tests/scan_samples/real/ yet — add real phone photos + ground_truth.json to tune threshold on real data.)")

    syn_files = {fp.name for subset, fp, _ in samples if subset == "synthetic"}
    base_agg, _ = _load_phase1_baseline(syn_files)

    fb_scores, fb_rows, fb_tune = [], [], []
    llm_scores, llm_rows, llm_tune = [], [], []
    llm_real_tune = []

    if not args.llm_only:
        print("\nRunning Tesseract + OpenCV + upgraded regex fallback...", flush=True)
        for idx, (subset, fp, gt) in enumerate(samples, start=1):
            print(f"  [fallback {idx}/{len(samples)}] {subset}/{fp.name}", flush=True)
            raw_bytes = fp.read_bytes()
            res_obj = None
            try:
                res_obj = extract_bill_with_fallback(raw_bytes, default_tax_rate=18.0)
                pred = _result_to_pred(res_obj)
            except Exception as exc:
                pred = {"error": f"{type(exc).__name__}: {exc}", "items": [], "latency_ms": 0.0}
            sc = _score_record(pred, gt, result_obj=res_obj, threshold=args.threshold)
            sc["file"] = f"{subset}/{fp.name}"
            sc["subset"] = subset
            fb_scores.append(sc)
            fb_rows.append({"file": f"{subset}/{fp.name}", "subset": subset, "pred": pred, "score": sc})
            fb_tune.append((res_obj, sc))

    if not args.fallback_only and is_vision_llm_configured():
        print(f"\nRunning Vision LLM extractor via LiteLLM (delay={delay_s:.1f}s)...", flush=True)
        for idx, (subset, fp, gt) in enumerate(samples):
            print(f"  [llm {idx + 1}/{len(samples)}] {subset}/{fp.name}", flush=True)
            raw_bytes = fp.read_bytes()
            res_obj = None
            pred = None
            for attempt in range(5):
                try:
                    pages = load_document_pages(raw_bytes, max_pages=5)
                    res_obj = extract_bill_with_vision_llm(pages, default_tax_rate=18.0)
                    pred = _result_to_pred(res_obj)
                    break
                except Exception as exc:
                    msg = str(exc)
                    m_wait = re.search(r"try again in ([0-9.]+)s", msg, re.IGNORECASE)
                    if ("rate_limit" in msg.lower() or "429" in msg) and attempt < 4:
                        wait_s = min(65.0, float(m_wait.group(1)) + 2.5) if m_wait else 25.0
                        print(f"    [rate limit] waiting {wait_s:.1f}s before retry {attempt + 1}/4...", flush=True)
                        time.sleep(wait_s)
                        continue
                    pred = {"error": f"{type(exc).__name__}: {exc}", "items": [], "latency_ms": 0.0}
                    break
            sc = _score_record(pred, gt, result_obj=res_obj, threshold=args.threshold)
            sc["file"] = f"{subset}/{fp.name}"
            sc["subset"] = subset
            llm_scores.append(sc)
            llm_rows.append({"file": f"{subset}/{fp.name}", "subset": subset, "pred": pred, "score": sc})
            llm_tune.append((res_obj, sc))
            if subset == "real":
                llm_real_tune.append((res_obj, sc))
            if idx < len(samples) - 1 and delay_s > 0:
                time.sleep(delay_s)
    elif not args.fallback_only:
        print("\nSkipping Vision LLM: no GROQ_API_KEY / VISION_API_KEY configured.")

    fb_agg = _aggregate(fb_scores)
    llm_agg = _aggregate(llm_scores)

    print(f"\n## Scan Bill Evaluation Summary (Threshold = {args.threshold:.2f}, N = {len(samples)})\n")
    print("| Metric | Phase 1 Baseline (synthetic 6) | Fallback (Tesseract + OpenCV + Regex) | Vision LLM |")
    print("|---|---:|---:|---:|")
    metrics = [
        ("Party Name Accuracy", "party_name"),
        ("GSTIN Accuracy (when present)", "gstin"),
        ("Invoice / Bill # Accuracy", "invoice_number"),
        ("Issue Date Accuracy", "issue_date"),
        ("Line-Item Accuracy (exact desc+qty+rate)", "line_items"),
        ("Grand Total Accuracy (±₹1)", "total"),
        ("Totals Reconciled Rate", "totals_reconciled"),
        ("Auto-Create Rate (Draft)", "auto_create_rate"),
        ("Wrong Auto-Create Rate", "wrong_auto_create_rate"),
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

    if real_count > 0:
        fb_syn_agg = _aggregate([s for s in fb_scores if s.get("subset") == "synthetic"])
        llm_syn_agg = _aggregate([s for s in llm_scores if s.get("subset") == "synthetic"])
        print(f"\n### Synthetic Only ({len(samples) - real_count} bills)\n")
        print("| Metric | Fallback (Tesseract + OpenCV + Regex) | Vision LLM |")
        print("|---|---:|---:|")
        for label, key in metrics:
            f_str = _fmt_ratio(fb_syn_agg.get(key)) if fb_syn_agg else "Skipped"
            l_str = _fmt_ratio(llm_syn_agg.get(key)) if llm_syn_agg else "Skipped"
            print(f"| {label} | {f_str} | {l_str} |")

    for title, rows in (("Fallback (Tesseract + OpenCV + Regex) — Per-Bill", fb_rows), ("Vision LLM — Per-Bill", llm_rows)):
        if not rows:
            continue
        print(f"\n### {title}\n")
        print("| Bill | Party | GSTIN | Bill # | Date | Items | Total | Reconciled | Auto-Create | Time | Notes |")
        print("|---|---|---|---|---|---:|---|---|---|---:|---|")
        for r in rows:
            s = r["score"]
            p = r["pred"]
            note = p.get("error") or p.get("totals_mismatch_note") or ""
            gst_cell = "N/A" if not s["gstin_applicable"] else ("✓" if s["gstin"] else "✗")
            auto_cell = "WRONG" if s["wrong_auto_create"] else ("✓" if s["auto_created"] else "Review")
            print(
                f"| `{r['file']}` "
                f"| {'✓' if s['party_name'] else '✗'} "
                f"| {gst_cell} "
                f"| {'✓' if s['invoice_number'] else '✗'} "
                f"| {'✓' if s['issue_date'] else '✗'} "
                f"| {s['items_matched']}/{s['items_total']} "
                f"| {'✓' if s['total'] else '✗'} "
                f"| {'✓' if s['totals_reconciled'] else '✗'} "
                f"| {auto_cell} "
                f"| {s['latency_ms']:.0f} ms "
                f"| {note[:60]} |"
            )

    _print_threshold_tuning("Vision LLM (All Samples)", llm_tune)
    if llm_real_tune:
        _print_threshold_tuning("Vision LLM (Real Phone Photos Only)", llm_real_tune)

    # Keep tracked last_eval_results.json free of local gitignored real/ bill contents
    fb_syn_rows = [r for r in fb_rows if r.get("subset") == "synthetic"]
    llm_syn_rows = [r for r in llm_rows if r.get("subset") == "synthetic"]
    out_json = SAMPLES_ROOT / "last_eval_results.json"
    out_json.write_text(
        json.dumps(
            {
                "threshold": args.threshold,
                "total_samples_evaluated": len(samples),
                "synthetic_count": len(samples) - real_count,
                "real_count": real_count,
                "phase1_baseline": base_agg,
                "fallback_all_summary": fb_agg,
                "vision_llm_all_summary": llm_agg,
                "fallback_synthetic": {"summary": _aggregate([r["score"] for r in fb_syn_rows]), "bills": fb_syn_rows},
                "vision_llm_synthetic": {"summary": _aggregate([r["score"] for r in llm_syn_rows]), "bills": llm_syn_rows},
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    print(f"\nSaved detailed results to {out_json}")


if __name__ == "__main__":
    main()
