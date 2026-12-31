# InvoiceAI — 3-Minute Live Demo Script

A tight, reproducible walkthrough for demonstrating **InvoiceAI** (automatic draft invoice creation from scanned bills, safety gates, MockPay payments, recurring invoices, Quick-Add, reminders, and measured evaluation).

---

## Pre-Demo Setup (run 1 minute before)

```powershell
cd "c:\Users\prabhat\Downloads\Invoice Managment"
.\.venv\Scripts\Activate.ps1
python run.py
```

- Open **`http://127.0.0.1:8000`** in your browser and log in (or sign up for a fresh account and click **Load sample data**).
- Keep these sample files open in a folder for quick drag-and-drop:
  - `tests/scan_samples/synthetic/01_clean_printed.png` *(auto-create happy path)*
  - `tests/scan_samples/synthetic/11_gst_multislab_roundoff.png` *(multi-slab CGST/SGST + discount + round-off `-₹0.44`)*
  - `tests/scan_samples/synthetic/18_pdf_multipage_invoice.pdf` *(2-page PDF)*
  - `tests/scan_samples/synthetic/03_thermal_receipt.png` *(faded thermal receipt)*
- Keep `.env` secret values out of screen-shares. *(App also runs offline with Tesseract fallback if no API key is set.)*

---

## Timed 3-Minute Walkthrough

### `0:00 – 0:45` | Headline Feature: Scan Bill → Auto-Created Draft
1. Click **Scan Bill** (`/scan`) in the sidebar. Point out:
   - Offline-ready UI (vendored HTMX & Alpine.js, no CDN required).
   - One-line privacy notice & **Cloud extraction** toggle in Business Settings.
   - Configurable **confidence threshold** (`80%` default; `95%` achieved `0.0%` wrong auto-creates on our 22-bill eval).
   - **Batch Upload Queue** with sequential pacing, HTTP 429 backoff, and image-hash caching.
2. Upload `01_clean_printed.png` and click **Scan & Extract**.
3. Show the automatic redirect straight to the new **Draft** invoice (`/invoices/{id}`):
   - **`Auto-created from scan`** badge and **`Draft`** status (never finalized, shared, or emailed automatically).
   - Exact vendor match/creation (`Sharma Kirana & General Store`), GSTIN, all 3 items, `18%` GST, total **`₹2,832.00`**.
   - Click **View Source Bill** to show the linked original image, **Switch to Sales/Purchase** direction toggle, and point out the one-click **Undo** button.

### `0:45 – 1:30` | Finalize → Share Link → MockPay → Live Dashboard
1. Click **Finalize Invoice** on the draft invoice.
2. Show the one-click **Copy** payment link, **Share on WhatsApp**, and **Download PDF** (with embedded QR code and Indian GST layout).
3. Click **Open Public Link** (`/pay/{token}`) → **Pay Now** → MockPay checkout:
   - Optional 5-second wow moment: try card `4000 0000 0000 0002` to show the **declined + retry** flow.
   - Select **UPI / QR**, enter `success@upi`, complete payment → **Payment Confirmed** via signed webhook.
4. Click **Back to Invoice** (status is now **`paid`**), then open **Dashboard** (`/dashboard`):
   - **Paid This Month** updated automatically.
   - **Activity Feed** shows `1 invoice auto-created today` with clickable link.

### `1:30 – 2:15` | Quick-Add from Text & Recurring Invoices
1. In the **Quick-Add** bar on `/dashboard`, type:
   ```text
   Bill Mehta Tech 15000 for website maintenance with 18% GST
   ```
   and click **Preview Draft**.
2. Show the **Preview & Confirm** page (nothing saved yet!), verify `₹15,000.00 + ₹2,700.00 GST = ₹17,700.00`, then click **Confirm & Save Draft**.
3. Open **Recurring** (`/recurring`):
   - Show creating a **Monthly** template (always generates safe **Drafts** via **APScheduler**).
   - Click **Pause / Resume** and **Run Now** (point out restart-safe deduplication: re-running the same scheduled period skips duplicates).

### `2:15 – 2:45` | Overdue Reminders & Safety Guarantees
1. Open **Reminders** (`/reminders`):
   - Show SMTP status (and `SMTP_TEST_RECIPIENT` safety redirect when testing).
   - Show **Auto-Reminders On/Off** per customer, pre-filled **WhatsApp** link, and **Sent Reminder Log** (each overdue reminder is locked to once per invoice due date — never sent twice).
2. Briefly note **Indian GST precision**: slab-grouped CGST + SGST with `ROUND_HALF_EVEN` rounding and explicit printed `Round-off` (`±₹1.00`, never invented), plus strict printed-tax mismatch flagging.

### `2:45 – 3:00` | Measured Accuracy & Verification Summary
Share these verified numbers from `eval_scan.py` and `pytest`:

| Metric (Threshold = 0.80, N = 22 bills) | Phase 1 Baseline (6 syn) | Fallback (Tesseract + OpenCV) | Vision LLM (`qwen3.8-27b`) |
|---|---:|---:|---:|
| Party Name Accuracy | 4/6 (66.7%) | 17/22 (77.3%) | **21/22 (95.5%)** |
| GSTIN Accuracy (when present) | 0/4 (0.0%) | 12/15 (80.0%) | **13/15 (86.7%)** |
| Invoice / Bill # Accuracy | 1/6 (16.7%) | 17/22 (77.3%) | **21/22 (95.5%)** |
| Issue Date Accuracy | 3/6 (50.0%) | 19/22 (86.4%) | **21/22 (95.5%)** |
| Line-Item Accuracy (exact desc+qty+rate) | 4/14 (28.6%) | 11/53 (20.8%) | **50/53 (94.3%)** |
| Grand Total Accuracy (±₹1) | 1/6 (16.7%) | 17/22 (77.3%) | **22/22 (100.0%)** |
| Totals Reconciled Rate | 0/6 (0.0%) | 1/22 (4.5%) | **21/22 (95.5%)** |
| Auto-Create Rate (Draft) | 0/6 (0.0%) | 0/22 (0.0%) | **21/22 (95.5%)** |
| Wrong Auto-Create Rate | 0/6 (0.0%) | 0/22 (0.0%) | 2/22 (9.1%)* |
| Avg Time per Bill | 1,122 ms | 1,918 ms | 19,437 ms** |

*\*Raising the threshold to **`0.95`** reduces Wrong Auto-Creates to **`0/22 (0.0%)`** while still auto-creating `18/22 (81.8%)` bills.*  
*\*\*Includes Groq free-tier 429 retry waits across 22 back-to-back bills; typical single-bill latency is ~2–6 s.*

- **Automated Test Suite:** **52 / 52 passing**
  - `48` unit & API tests (`pytest tests --ignore=tests/test_smoke.py --ignore=tests/test_phase5_e2e.py -v`)
  - `2` Phase 5 Playwright E2E tests (`test_phase5_e2e.py`: upload → auto-create → finalize → share → MockPay → dashboard at `1280px` & `390px`)
  - `2` Playwright smoke tests (`test_smoke.py`: full 5-journey smoke at `1280px` & `390px`)
- **Re-run Commands:**
  ```powershell
  .\.venv\Scripts\python.exe eval_scan.py --synthetic-only
  .\.venv\Scripts\python.exe -m pytest tests/test_phase5_e2e.py -v
  ```
