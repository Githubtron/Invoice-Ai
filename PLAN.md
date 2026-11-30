# InvoiceAI — Project Plan

## Overview
Invoice management web app for Indian MSMEs: shop owners, freelancers, accountants.
Stack: FastAPI + Jinja2 + HTMX + Alpine.js + SQLite + ReportLab + pytesseract + scikit-learn + LiteLLM.

---

## Pages & Screens

### Auth
| Page | URL | Purpose |
|------|-----|---------|
| Signup | `/signup` | Name, email, password, business name |
| Login | `/login` | Email + password |
| Logout | `/logout` | POST, redirect to login |

### App Shell (all require login)
| Page | URL | Purpose |
|------|-----|---------|
| Dashboard | `/dashboard` | KPIs, charts, "Who owes me", onboarding checklist |
| Invoices List | `/invoices` | Filtered/sorted/paginated invoice table |
| Invoice Create | `/invoices/new` | Fast invoice builder |
| Invoice Detail | `/invoices/{id}` | View, PDF, pay link, record payment, refund |
| Invoice Edit | `/invoices/{id}/edit` | Edit draft/unpaid invoice |
| Customers List | `/customers` | Search, add, edit, delete |
| Customer Detail | `/customers/{id}` | Customer info + their invoices + totals |
| Items Catalogue | `/items` | Saved products/services with price & tax |
| Payments | `/payments` | Payment history with filters & event timeline |
| Scan Bill | `/scan` | Upload/capture bill photo → pre-filled invoice |
| Assistant | `/assistant` | Chat with AI about your data |

### Public (no login)
| Page | URL | Purpose |
|------|-----|---------|
| Public Invoice | `/pay/{token}` | Customer sees invoice + pay button |
| MockPay Checkout | `/mockpay/checkout/{order_id}` | Fake payment gateway |
| Payment Result | `/pay/{token}/result` | Success/failure/pending screen |

### MockPay Control Panel (dev only)
| Page | URL | Purpose |
|------|-----|---------|
| Control Panel | `/mockpay/control` | Force outcomes, delay webhooks |

---

## Data Model

All money values stored as **integer paise** (₹1.00 = 100 paise). Never floats.

```
users
  id              INTEGER PK
  email           TEXT UNIQUE NOT NULL
  password_hash   TEXT NOT NULL
  name            TEXT NOT NULL
  business_name   TEXT
  gst_number      TEXT
  address         TEXT
  phone           TEXT
  onboarding_done BOOLEAN DEFAULT FALSE
  created_at      DATETIME

customers (scoped to user)
  id              INTEGER PK
  user_id         INTEGER FK -> users.id
  name            TEXT NOT NULL
  email           TEXT
  phone           TEXT
  address         TEXT
  gst_number      TEXT
  created_at      DATETIME

items (scoped to user)
  id              INTEGER PK
  user_id         INTEGER FK -> users.id
  name            TEXT NOT NULL
  description     TEXT
  default_price   INTEGER NOT NULL  (paise)
  tax_rate        REAL DEFAULT 18.0 (percent, e.g. 18.0 for 18%)
  unit            TEXT DEFAULT 'unit'
  created_at      DATETIME

invoices (scoped to user)
  id              INTEGER PK
  user_id         INTEGER FK -> users.id
  customer_id     INTEGER FK -> customers.id
  invoice_number  TEXT UNIQUE NOT NULL  (auto: INV-YYYYMM-NNNN)
  issue_date      DATE NOT NULL
  due_date        DATE NOT NULL
  discount_paise  INTEGER DEFAULT 0
  notes           TEXT
  share_token     TEXT UNIQUE  (for public link)
  is_draft        BOOLEAN DEFAULT TRUE
  created_at      DATETIME
  updated_at      DATETIME

  -- STATUS IS DERIVED (property, not column):
  --   draft        → is_draft = True
  --   paid         → sum(captured payments) >= total
  --   partially_paid → 0 < sum(captured payments) < total
  --   overdue      → unpaid and due_date < today
  --   unpaid       → not draft, no payments, not overdue
  --   refunded     → has refund covering full amount

invoice_items
  id              INTEGER PK
  invoice_id      INTEGER FK -> invoices.id
  description     TEXT NOT NULL
  quantity         REAL NOT NULL DEFAULT 1
  unit_price      INTEGER NOT NULL  (paise)
  tax_rate        REAL DEFAULT 18.0
  category        TEXT  (ML-suggested)

  -- computed: amount = quantity * unit_price
  -- computed: tax = amount * tax_rate / 100
  -- computed: total = amount + tax

payment_orders (MockPay orders)
  id              INTEGER PK
  invoice_id      INTEGER FK -> invoices.id
  mockpay_order_id TEXT UNIQUE  (mpay_order_xxx)
  amount          INTEGER NOT NULL (paise)
  currency        TEXT DEFAULT 'INR'
  receipt         TEXT
  status          TEXT DEFAULT 'created'  (created/attempted/paid)
  created_at      DATETIME

payment_attempts
  id              INTEGER PK
  order_id        INTEGER FK -> payment_orders.id
  mockpay_payment_id TEXT UNIQUE (mpay_pay_xxx)
  method          TEXT  (upi/card/netbanking)
  amount          INTEGER NOT NULL (paise)
  status          TEXT DEFAULT 'created' (created/authorized/captured/failed/refunded)
  card_last4      TEXT
  card_network    TEXT
  upi_id          TEXT
  bank_name       TEXT
  fee_paise       INTEGER DEFAULT 0
  tax_on_fee      INTEGER DEFAULT 0
  error_code      TEXT
  error_description TEXT
  created_at      DATETIME
  updated_at      DATETIME

payment_events (webhook event log)
  id              INTEGER PK
  event_id        TEXT UNIQUE  (idempotency key)
  event_type      TEXT NOT NULL
  payment_id      INTEGER FK -> payment_attempts.id
  order_id        INTEGER FK -> payment_orders.id
  payload         TEXT  (JSON)
  signature       TEXT
  processed       BOOLEAN DEFAULT FALSE
  created_at      DATETIME

refunds
  id              INTEGER PK
  payment_id      INTEGER FK -> payment_attempts.id
  amount          INTEGER NOT NULL (paise)
  reason          TEXT
  status          TEXT DEFAULT 'created' (created/processed/failed)
  mockpay_refund_id TEXT UNIQUE
  created_at      DATETIME

llm_logs
  id              INTEGER PK
  user_id         INTEGER FK -> users.id
  prompt          TEXT
  response        TEXT
  model           TEXT
  tokens_used     INTEGER
  cache_hit       BOOLEAN DEFAULT FALSE
  created_at      DATETIME
```

---

## User Journeys

### J1: First-time signup & onboarding
Signup → Dashboard with checklist → Add business details → Add first customer → Create first invoice → (optional) Try Scan Bill

### J2: Create invoice for returning customer (< 30 seconds)
Dashboard → "New Invoice" → Type customer name (autocomplete) → Add items from catalogue → Review live totals → Save → Share via WhatsApp

### J3: Share & get paid
Invoice detail → Copy payment link or WhatsApp share → Customer opens public link → Pays via MockPay → Webhook updates invoice → Owner sees "Paid" on dashboard

### J4: Failed payment & retry
Customer on checkout → Card declined → Sees error → Tries UPI → Succeeds → Invoice marked paid

### J5: Partial payment & balance
Customer pays part → Invoice shows "Partially Paid" with balance → Customer pays rest → Invoice "Paid"

### J6: Refund
Invoice detail → Refund button → Enter amount → Confirm → Refund processed → Status updated

### J7: Scan a bill
Scan Bill page → Upload/capture photo → OCR extracts data → Pre-filled invoice form shown beside image → User corrects & saves

### J8: Find & fix an old invoice
Search or filter invoice list → Open invoice → Edit → Save → Changes reflected

### J9: Ask the assistant
Assistant page → "Who owes me money?" → Streamed response with links to invoices/customers

### J10: Accountant bulk workflow
Invoice list → Filter by date/status → Bulk mark paid / export

---

## Build Order

### Phase 0: Foundation
1. Create project structure, `pyproject.toml` / `requirements.txt`
2. `.env.example` with all config keys
3. SQLAlchemy models for all tables
4. `create_all` on startup
5. App factory (`create_app`) with Jinja2, static files, error handlers
6. Health route `GET /health` → `{"status": "ok"}`
7. `seed.py`: 1 demo user (demo@example.com / password123), 6 customers, 20 invoices in mixed states, some payments
8. **Verify**: start app, hit `/health`, run seed, check DB has data

### Phase 1: App Shell & Auth
1. Base layout: sidebar (desktop) / bottom tabs (mobile)
2. CSS: variables, mobile-first, one file
3. Auth: signup, login, logout, session middleware, CSRF
4. Flash messages & toasts (Alpine.js)
5. Global search bar (HTMX)
6. Empty states, loading indicators
7. Dashboard skeleton with onboarding checklist + "load sample data"
8. **Verify**: signup → login → see dashboard → logout → redirect

### Phase 2: Core Invoicing
1. Customers CRUD with search
2. Items catalogue CRUD
3. Invoice create form: autocomplete, live totals (HTMX), autosave
4. Invoice list: filters, sort, pagination
5. Invoice detail: status badge, actions
6. Invoice edit & duplicate
7. Dashboard KPIs, chart, "Who owes me"
8. **Verify**: full J2 journey, filters work, totals correct

### Phase 3: PDF & Sharing
1. ReportLab PDF generation (business info, GST, items, QR code)
2. Public invoice page via share token
3. Download PDF button, WhatsApp share link
4. **Verify**: generate PDF, open public link, check content

### Phase 4: MockPay Gateway
1. MockPay module: API (create order, fetch, refund), key auth
2. Checkout page: UPI, Card, Netbanking with validation
3. Deterministic test inputs & outcome simulation
4. Webhook system: HMAC signing, async delivery, retries
5. Merchant integration: payment link on invoice, webhook handler
6. Payment/refund flows, partial payments
7. Reconciliation background task
8. Control panel for forcing outcomes
9. Payments page with history & timeline
10. **Verify**: J3, J4, J5, J6 journeys end-to-end

### Phase 5: Scan Bill (OCR)
1. Upload/camera capture UI
2. Pillow preprocessing + Tesseract OCR
3. Regex parsing for vendor, date, items, total
4. Pre-filled form with image preview
5. Graceful fallback if Tesseract missing
6. **Verify**: scan sample bill → verify extracted data → save as invoice

### Phase 6: Expense Categorizer
1. `ml/expenses.csv` with 300+ labelled descriptions
2. `ml/train.py`: TF-IDF + LogisticRegression, print accuracy
3. Category suggestion on invoice items
4. User can override suggestion
5. Fallback to "Other" if model missing
6. **Verify**: train model, check accuracy > 80%, verify suggestion in UI

### Phase 7: AI Assistant
1. Chat UI with SSE streaming
2. LiteLLM integration with tool functions (read-only, user-scoped)
3. Exact-match cache, logging to llm_logs
4. Graceful degradation without API key
5. **Verify**: ask a question, see streamed response with links

### Phase 8: Hardening & Docs
1. pytest unit tests: totals, status derivation, data isolation, payments
2. Playwright smoke tests: J1-J8 at 390px and 1280px
3. Security: CSRF, rate limiting, input validation, query scoping
4. Accessibility: labels, focus, contrast
5. README with full setup, testing guide, MockPay docs, screenshots
6. Manual test checklist
7. **Verify**: all tests pass, README instructions work from scratch

---

## Project Structure (target)
```
invoiceai/
├── app/
│   ├── __init__.py          # create_app factory
│   ├── config.py            # Settings from .env
│   ├── database.py          # SQLAlchemy engine & session
│   ├── models.py            # All SQLAlchemy models
│   ├── auth.py              # Signup, login, logout, session middleware
│   ├── routes/
│   │   ├── dashboard.py
│   │   ├── invoices.py
│   │   ├── customers.py
│   │   ├── items.py
│   │   ├── payments.py
│   │   ├── scan.py
│   │   ├── assistant.py
│   │   └── public.py        # Public invoice & payment result pages
│   ├── services/
│   │   ├── invoice_service.py
│   │   ├── payment_service.py
│   │   ├── pdf_service.py
│   │   ├── ocr_service.py
│   │   └── categorizer.py
│   ├── mockpay/
│   │   ├── __init__.py
│   │   ├── api.py           # MockPay API endpoints
│   │   ├── checkout.py      # Checkout UI routes
│   │   ├── provider.py      # PaymentProvider interface
│   │   ├── webhook.py       # Webhook delivery & signing
│   │   └── control.py       # Control panel
│   ├── templates/
│   │   ├── base.html
│   │   ├── auth/
│   │   ├── dashboard.html
│   │   ├── invoices/
│   │   ├── customers/
│   │   ├── items/
│   │   ├── payments/
│   │   ├── scan.html
│   │   ├── assistant.html
│   │   ├── public/
│   │   ├── mockpay/
│   │   └── errors/
│   └── static/
│       ├── style.css
│       └── logo.svg
├── ml/
│   ├── expenses.csv
│   ├── train.py
│   └── model.pkl
├── tests/
│   ├── conftest.py
│   ├── test_invoices.py
│   ├── test_payments.py
│   ├── test_webhooks.py
│   ├── test_ocr.py
│   ├── test_categorizer.py
│   └── test_smoke.py        # Playwright
├── seed.py
├── run.py                    # Entry point: python run.py
├── requirements.txt
├── .env.example
├── PLAN.md
└── README.md
```

---

## Key Decisions
- **Money as paise**: All amounts are integers. ₹100.50 = 10050 paise. Display formatted with Jinja2 filter.
- **Derived invoice status**: No status column. Computed from `is_draft`, payments sum, refunds, and `due_date` vs today.
- **MockPay as separate module**: Own URL prefix, own API keys, own templates. App talks to it through `PaymentProvider` interface only.
- **No build step**: HTMX + Alpine.js from CDN. One CSS file. Jinja2 templates.
- **SQLite**: Zero config. File-based. Good enough for MSME scale.
- **Session auth**: Signed cookies via itsdangerous. No JWT complexity.
- **Mobile-first CSS**: Base styles for mobile, `@media (min-width: 768px)` for desktop.

---

## Test Credentials (after seed)
- **Demo user**: demo@example.com / password123
- **MockPay keys**: mpay_key_test / mpay_secret_test

## MockPay Test Inputs (Phase 4)
| Input | Outcome |
|-------|---------|
| UPI: success@upi | Payment succeeds |
| UPI: fail@upi | Payment fails |
| UPI: timeout@upi | Times out |
| Card: 4111 1111 1111 1111 | Success |
| Card: 4000 0000 0000 0002 | Declined |
| Card: 4000 0000 0000 0069 | Expired card |
| Card: 4000 0000 0000 0127 | Insufficient funds |
| OTP: 123456 | Correct OTP |
| OTP: 000000 | Wrong OTP |
| Netbanking: any bank → approve | Success |
| Netbanking: any bank → decline | Failure |
