# Deploying InvoiceAI for Free (Render + Neon Postgres)

This guide deploys **InvoiceAI** on **Render's Free Web Service** backed by **Neon's Free Serverless PostgreSQL** with scheduled background tasks triggered by **GitHub Actions** — all while keeping local development on SQLite + APScheduler unchanged.

---

## Architecture Overview

| Component | Local Development | Production (Free Tier) |
|---|---|---|
| **Database** | SQLite (`sqlite:///./invoiceai.db`) | Neon PostgreSQL (`postgresql://...?sslmode=require`) |
| **Bill Source Images** | Compressed JPEG in DB (`<= 300 KB`) | Compressed JPEG in DB (`<= 300 KB`, no disk needed) |
| **Scheduler** | `SCHEDULER_MODE=internal` (APScheduler) | `SCHEDULER_MODE=external` (`POST /internal/cron`) |
| **Workers** | `uvicorn run:app --reload` | Single worker (`--workers 1`) to fit in 512 MB RAM |
| **Heavy Libraries** | Lazy-loaded | OpenCV & scikit-learn lazy-loaded on first use |
| **OCR Language Packs** | Local Tesseract install | `tesseract-ocr` + Hindi (`hin`) + Kannada (`kan`) |
| **Health Endpoint** | `/healthz` (and `/health`) | `/healthz` |

---

## Step 1: Create a Free Neon PostgreSQL Database

1. Go to https://neon.tech and sign up (free tier, no credit card required).
2. Click **New Project** → pick a name (e.g., `invoiceai`) and the region closest to your Render region (e.g., Singapore or Oregon).
3. Copy the **Connection String** (looks like):
   ```text
   postgresql://neondb_owner:PASSWORD@ep-xxxx.region.aws.neon.tech/neondb?sslmode=require
   ```
   > InvoiceAI automatically normalizes `postgres://` and `postgresql://` URLs to `postgresql+psycopg://` (using `psycopg[binary]` v3).

---

## Step 2: Deploy on Render Free Web Service

1. Push your latest commits to GitHub:
   ```powershell
   git push origin main
   ```
2. Go to https://dashboard.render.com → **New +** → **Blueprint**.
3. Select your repository (`Githubtron/Invoice-Ai`, branch `main`).
4. Render reads [render.yaml](render.yaml) automatically and sets:
   - `DEBUG=false`
   - `COOKIE_SECURE=true`
   - `SCHEDULER_MODE=external`
   - `MOCKPAY_DB_PATH=/tmp/mockpay_gateway.db`
   - `SECRET_KEY` (auto-generated)
   - `CRON_SECRET` (auto-generated)
   - `healthCheckPath: /healthz`
5. Fill in the prompted environment variables:
   - **`DATABASE_URL`**: paste your Neon connection string from Step 1.
   - **`BASE_URL`**: leave blank for the first deploy; once Render assigns your URL (e.g., `https://invoiceai.onrender.com`), set `BASE_URL=https://invoiceai.onrender.com` (no trailing slash) and redeploy once.
   - **`GROQ_API_KEY`** *(optional)*: enables Vision-LLM bill scanning, Quick-Add, and AI Assistant. Leave blank to run in Tesseract + regex fallback mode.
   - **`SMTP_HOST` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_FROM`** *(optional)*: enables email reminders.
6. Click **Apply** and wait ~3–5 minutes for the Docker image to build and start.
7. After startup, copy the auto-generated **`CRON_SECRET`** from Render → Service → **Environment**.

---

## Step 3: Set Up the GitHub Actions Cron Workflow

In `SCHEDULER_MODE=external`, Render does not run APScheduler or background polling loops (so Neon can sleep normally). Instead, GitHub Actions hits `POST /internal/cron` every 15 minutes.

1. In your GitHub repository, go to **Settings → Secrets and variables → Actions → New repository secret** and add:
   - **`APP_URL`**: your Render URL without a trailing slash (e.g., `https://invoiceai.onrender.com`).
   - **`CRON_SECRET`**: the exact value copied from Render's Environment tab.

2. Create `.github/workflows/cron.yml` in your repo:

```yaml
name: InvoiceAI External Cron

on:
  schedule:
    - cron: "*/15 * * * *"
  workflow_dispatch:

jobs:
  trigger-cron:
    runs-on: ubuntu-latest
    timeout-minutes: 3
    steps:
      - name: Call POST /internal/cron (retries on 503 cold start)
        env:
          APP_URL: ${{ secrets.APP_URL }}
          CRON_SECRET: ${{ secrets.CRON_SECRET }}
        run: |
          set -euo pipefail
          URL="${APP_URL%/}/internal/cron"
          for attempt in 1 2 3 4; do
            HTTP_CODE=$(curl -sS -o /tmp/cron_body.json -w "%{http_code}" \
              -X POST "$URL" \
              -H "X-Cron-Secret: $CRON_SECRET" \
              -H "Accept: application/json" \
              --max-time 45 || echo "000")
            echo "Attempt $attempt -> HTTP $HTTP_CODE"
            cat /tmp/cron_body.json || true
            echo ""
            if [ "$HTTP_CODE" = "200" ]; then
              exit 0
            fi
            if [ "$HTTP_CODE" = "503" ] || [ "$HTTP_CODE" = "502" ] || [ "$HTTP_CODE" = "000" ]; then
              sleep 10
              continue
            fi
            exit 1
          done
          exit 1
```

Each call to `POST /internal/cron` is **idempotent** and catches up on missed runs:
1. Creates any recurring draft invoices due since the last run (deduplicated via `recurring_invoice_runs`).
2. Sends/logs eligible overdue reminders once per `(invoice, due_date)` (deduplicated via `reminder_logs.reminder_key`).
3. Retries any undelivered MockPay webhooks and reconciles stale pending orders.
4. Writes a row to `cron_run_logs` with counts and duration.

---

## Step 4: Cold Starts & Memory Limits

- **Render Free Tier (512 MB RAM)** sleeps after ~15 minutes of inactivity and wakes in ~30–60 seconds. Running a single uvicorn worker (`--workers 1`) and lazy-loading OpenCV & scikit-learn keeps idle RAM low.
- **Neon Free Tier** auto-suspends compute after ~5 minutes of inactivity and resumes in ~1–3 seconds.
- On startup and request checkout, InvoiceAI automatically retries transient connection errors with exponential backoff. If the database is still resuming, browser visitors see a friendly **"Waking up the database…"** page (`503`, `Retry-After: 3`) that auto-reloads, while API/cron routes return JSON `503` (`{"status": "waking_up"}`).

---

## Step 5: Verify Your Live Deployment

1. **Health check**:
   ```powershell
   curl.exe https://your-app.onrender.com/healthz
   ```
   Expected: `{"status":"ok","app":"InvoiceAI"}`

2. **First account & demo data**:
   - Open `https://your-app.onrender.com/signup`, create an account, and click **Load sample data** on the dashboard.
   - Open **Scan Bill**, upload a photo, and verify **View Source Bill** loads from PostgreSQL (`/scan/records/{id}/source`).

3. **Manual cron test**:
   ```powershell
   curl.exe -X POST https://your-app.onrender.com/internal/cron -H "X-Cron-Secret: YOUR_CRON_SECRET"
   ```
   Expected: `{"status":"ok","run_id":1,"recurring_created":...,"reminders_sent":...,"webhooks_retried":...,"orders_reconciled":...,"duration_ms":...}`

4. **Check `BASE_URL` links**:
   - Open any invoice detail page and confirm the share link, QR code, and WhatsApp link start with `https://your-app.onrender.com/pay/...`.

---

## Local Development (Unchanged)

No Postgres or cron setup is required locally:

```powershell
.\.venv\Scripts\Activate.ps1
Copy-Item .env.example .env
python seed.py
python run.py
```

By default, `.env.example` uses `DATABASE_URL=sqlite:///./invoiceai.db` and `SCHEDULER_MODE=internal` (APScheduler).
