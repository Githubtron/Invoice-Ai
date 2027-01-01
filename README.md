# InvoiceAI

Simple, fast invoice management built for Indian MSMEs (shop owners, freelancers, and accountants).

---

## Features

- **Fast Invoicing (< 30 seconds)**: Returning customer autocomplete, inline "Add new customer", saved items catalogue, live GST totals in integer paise, remembered tax rate, draft autosave, and one-click invoice duplication.
- **Dashboard & Collections**: Clickable KPI cards (Money Owed, Paid This Month, Overdue, Drafts), clickable status breakdown chart, and a "Who Owes Me" list with Copy Payment Link, WhatsApp (`wa.me`), and Record Payment actions.
- **PDF & Public Share Links**: ReportLab A4 tax invoice PDFs with GSTIN, itemized taxes, payment status, and a scannable QR code pointing to the token-protected public invoice page (`/pay/{token}`).
- **MockPay Gateway (`/mockpay`)**: Decoupled mock payment gateway behind a `PaymentProvider` interface with UPI (polling + simulated QR), Card (Luhn/expiry/CVV validation + 3-D Secure OTP), Netbanking, HMAC-SHA256 signed webhooks with retries & idempotency, background reconciliation, partial payments, refunds, fee simulation (2% + 18% GST), and a Demo Control Panel (`/mockpay/control`).
- **Scan Bill (OCR)**: Upload or capture a bill photo on mobile/desktop; Pillow preprocesses the image, Tesseract extracts text, regex heuristics parse vendor/date/items/total, and a side-by-side editable invoice form opens.
- **ML Expense Categorizer**: TF-IDF + LogisticRegression model trained on 360 labelled Indian MSME items (`ml/expenses.csv`) suggests categories across `Kitchen Supplies`, `Transport`, `Utilities`, `Salary`, `Equipment`, `Marketing`, `Rent`, and `Other`.
- **Optional AI Assistant**: SSE-streamed chat backed by LiteLLM calling safe, read-only, user-scoped tools (never raw SQL) with exact-match caching and `llm_logs`. Gracefully disabled if no API key is configured.

---

## Windows Setup

### 1. Create a virtual environment and install dependencies
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Install Playwright browser (needed for browser smoke tests)
```powershell
playwright install chromium
```

### 3. Configure environment variables
Copy `.env.example` to `.env`:
```powershell
Copy-Item .env.example .env
```
To enable the optional AI Assistant, set `GROQ_API_KEY` in `.env` (uses `LITELLM_MODEL=groq/qwen/qwen3.8-27b` by default).

### 4. (Optional) Install Tesseract OCR on Windows for Scan Bill
1. Download the Windows installer from [UB-Mannheim Tesseract](https://github.com/UB-Mannheim/tesseract/wiki).
2. Install to the default folder `C:\Program Files\Tesseract-OCR\`.
3. Set `TESSERACT_CMD=C:\Program Files\Tesseract-OCR\tesseract.exe` in `.env` (or add that folder to your Windows `PATH`).
4. If Tesseract is missing, InvoiceAI shows a clear setup message and still lets you type line items beside the uploaded bill image.

### 5. (Optional) Train the ML Expense Categorizer
A trained `ml/model.pkl` is included. To retrain and print held-out accuracy:
```powershell
python ml\train.py
```

---

## Running & Seeding

1. **Seed demo data** (`demo@example.com` / `password123`, 6 customers, 6 catalogue items, 20 invoices in mixed states, payments, and a refund):
   ```powershell
   python seed.py
   ```
2. **Start the app**:
   ```powershell
   python run.py
   ```
3. Open `http://127.0.0.1:8000` in your browser.

---

## Running Tests

Run all unit/integration tests and Playwright browser smoke tests (desktop 1280px & mobile 390px):
```powershell
pytest -v
```
Run only unit/API tests (fast):
```powershell
pytest --ignore=tests/test_smoke.py -v
```
Run only Playwright smoke tests:
```powershell
pytest tests/test_smoke.py -v
```

---

## MockPay Testing Guide

MockPay runs in **TEST MODE** (no real money, no external calls). Every test input is listed on the checkout page too.

### UPI IDs
| UPI ID | Outcome |
|---|---|
| `success@upi` | Succeeds after brief approval wait |
| `fail@upi` | Declined by bank |
| `timeout@upi` | Times out waiting for approval |
| `pending@upi` | Stays pending ~2.5s, then succeeds |

### Cards (OTP: `123456` passes, `000000` fails)
| Card Number | Outcome |
|---|---|
| `4111 1111 1111 1111` | Succeeds after OTP `123456` |
| `4000 0000 0000 0002` | Declined after 3DS OTP |
| `4000 0000 0000 0069` | Rejected as expired card |
| `4000 0000 0000 0127` | Declined for insufficient funds |
| `5500 0000 0000 0004` | Pending then succeeds |

### Netbanking
- Any normal bank (`HDFC Bank`, `SBI`, `ICICI Bank`, etc.) → **Approve** (succeeds), **Decline** (fails), **Cancel** (user abandons).
- `Demo Down Bank (Outage)` → Immediately fails with `BANK_DOWN`.

### Demo Control Panel (`/mockpay/control`)
Force the next payment outcome, delay webhooks, drop the next webhook (then click **Reconcile Pending** on `/payments`), duplicate a webhook, or send `payment.captured` before `payment.authorized` (out-of-order).

---

## Manual Demo & Test Checklist

- [ ] **Signup & Onboarding**: Sign up at `/signup` -> complete checklist or click **Load sample data** -> check Dashboard KPIs and clickable chart.
- [ ] **Create Invoice (<30s)**: Click **New Invoice** -> type customer name (or click `+ New customer`) -> pick catalogue item -> verify live GST & grand total -> **Save & Finalize**.
- [ ] **PDF & Public Share**: Click **Download PDF** (verify QR code) -> click **Open Public Link** (`/pay/{token}`) without logging in.
- [ ] **MockPay Failure + Retry + Partial Payment**: On `/pay/{token}`, enter half the balance -> **Pay Now** -> try declined card `4000 0000 0000 0002` + OTP `123456` -> retry with `success@upi` -> verify invoice status becomes **Partially Paid**.
- [ ] **Pay Remaining & Refund**: Pay remaining balance -> verify **Paid** -> log in as merchant -> open `/payments` (check fees & event timeline) -> open invoice and issue a **Refund**.
- [ ] **Scan Bill**: Open `/scan` -> upload a bill photo -> review/edit extracted fields beside the image -> **Save Invoice**.
- [ ] **AI Assistant**: Open `/assistant` -> click a prompt chip -> observe streamed response and clickable links.
- [ ] **Mobile Check**: Resize browser to `390px` width -> verify bottom navigation bar, mobile drawer, and zero horizontal scrolling.

---

## Screenshots

### Desktop Dashboard & Who Owes Me
![Desktop Dashboard & Who Owes Me](docs/screenshots/dashboard.png)

### Fast Invoice Builder with Live Totals
![Fast Invoice Builder with Live Totals](docs/screenshots/invoice-builder.png)

### MockPay Hosted Checkout & 3DS OTP
![MockPay Hosted Checkout & 3DS OTP](docs/screenshots/mockpay-checkout.png)

### Mobile 390px Responsive View
<img src="docs/screenshots/mobile-view.png" alt="Mobile 390px Responsive View" width="390" />
