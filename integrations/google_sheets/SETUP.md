# Google Sheets Mini-CRM Setup (5 Minutes, Zero Cost)

This integration turns a plain Google Sheet into an idempotent **Lead-to-Sale CRM & Keyword Attribution dashboard** powered by Google Apps Script—no GCP Service Account JSON keys or paid servers required.

## 1. Create the Google Sheet
1. Go to https://sheets.new and name the sheet (e.g., `Threads Florist Mini-CRM`).
2. Copy the Sheet's browser URL if you want clickable CRM links inside Telegram alerts (optional `SHEETS_VIEW_URL`).

## 2. Paste `Code.gs`
1. In the Sheet, open **Extensions → Apps Script**.
2. Delete the placeholder `myFunction()` in `Code.gs`.
3. Paste the entire contents of [`Code.gs`](./Code.gs) and click **Save** (`Ctrl+S` / `Cmd+S`).

## 3. Set Your Webhook Secret (Never Hardcoded)
1. In Apps Script, click **Project Settings** (gear icon on the left).
2. Scroll to **Script Properties** → click **Add script property**:
   - **Property:** `WEBHOOK_SECRET`
   - **Value:** any strong random string (e.g. generate one with `python3 -c "import secrets; print(secrets.token_urlsafe(24))"`).
3. Click **Save script properties**.

## 4. Initialize Tabs, Dropdowns, and Formulas
1. Return to the **Editor** (`< >` icon).
2. Select **`setupSheet`** in the top function dropdown and click **Run** (approve Google's permission prompt once for your own Sheet).
3. Switch back to your Google Sheet—you should now see 3 tabs:
   - **`Leads`** — 15 columns (`lead_id` through `notes`), `status` dropdown (`New`, `Contacted`, `Quoted`, `Paid`, `Lost`, `False Positive`), and Rupiah/latency formatting.
   - **`Attribution`** — Live `COUNTIFS` / `SUMIFS` / `UNIQUE` breakdowns by **`keyword_source`**, **`area_detected`**, and **`category`** (Total Leads, Urgent Leads, Paid Orders, Conversion Rate %, Total Revenue Rp, Avg Order Value Rp, False Positive %).
   - **`SystemHealth`** — Optional daily heartbeat & error log.

> Running `setupSheet()` again later safely repairs headers/formulas **without wiping existing rows in `Leads`**.

## 5. Deploy as a Web App
1. In Apps Script, click **Deploy → New deployment**.
2. Click the gear icon next to **Select type** → choose **Web app**.
3. Configure:
   - **Description:** `Threads Watcher CRM Webhook`
   - **Execute as:** `Me`
   - **Who has access:** `Anyone` *(safe because every `POST` requires `WEBHOOK_SECRET`)*
4. Click **Deploy** and copy the **Web app URL** (`https://script.google.com/macros/s/.../exec`).

## 6. Add Optional GitHub Secrets / Variables
In your GitHub repo (**Settings → Secrets and variables → Actions**):
- **Secret `SHEETS_WEBHOOK_URL`:** paste the Web App URL from Step 5.
- **Secret `SHEETS_WEBHOOK_SECRET`:** paste the exact same `WEBHOOK_SECRET` from Step 3.
- **Variable `SHEETS_VIEW_URL`** *(optional)*: paste the normal Google Sheet URL (`https://docs.google.com/spreadsheets/d/...`) to show an `Open CRM Sheet →` link in Telegram alerts.

If `SHEETS_WEBHOOK_URL` is unset, `watch_threads.py` skips Sheet logging cleanly with one info log and continues sending Telegram alerts normally.

## 7. Enable 1-Tap Telegram Buttons, Receipt OCR & `/paid` Command (Zero-Scroll CRM)
Update your existing Apps Script project without changing your Web App URL:
1. Paste the latest [`Code.gs`](./Code.gs) and click **Save**.
2. In **Project Settings → Script Properties**, add these properties alongside `WEBHOOK_SECRET`:
   - `TELEGRAM_BOT_TOKEN` = your florist Telegram bot token
   - `TELEGRAM_CHAT_ID` = your florist Telegram group chat ID (restricts bot actions to your group)
   - `WEB_APP_URL` = your deployed Web App URL (`https://script.google.com/macros/s/.../exec`)
   - `GEMINI_API_KEY` *(optional)* = your Google AI Studio API key (enables automatic **bukti transfer** photo OCR via Gemini Vision)
   - `GEMINI_MODEL` *(optional)* = override model (defaults to `gemini-3.5-flash-lite`)
3. Click **Deploy → Manage deployments → Edit (pencil icon) → Version: New version → Deploy** *(keeps the exact same URL—no need to edit GitHub Secrets!)*.
4. If setting up the webhook for the first time, select **`registerTelegramWebhook`** in the Editor and click **Run** once.

### Daily Team Workflow in Telegram (Never Open Sheets Manually)
- **Claim a lead:** Tap **`Claim`** on the alert card → button updates to `Claimed by @admin · HH:MM WIB` (prevents duplicate DMs!) and auto-fills `status = Contacted` + `first_reply_at`.
- **Record a sale via Bukti Transfer photo (auto-OCR + visual suspicion check):**
  - Reply to a lead card (or the `Paid` prompt) with a screenshot of the bank/QRIS/e-wallet transfer receipt — OR send the receipt photo directly anywhere in the group with caption **`/paid @username`** (or just `@username`).
  - Gemini Vision extracts the Rupiah transfer amount + bank/method and checks for obvious visual tampering or `PENDING`/`FAILED` status. Clean receipts log `Paid` immediately; flagged receipts pause with a **`Confirm Paid (Sudah Cek Mutasi)`** button so your team verifies bank mutation first.
- **Record a sale by typing the amount:** Tap **`Paid`** → Telegram automatically opens your keyboard in Reply mode → type just the amount (e.g. `450k`, `1.5jt`, `450000`) → updates `Leads`, updates the card button, and auto-deletes the temporary prompt!
- **Record a sale 1–2 days later (no scrolling):** Type **`/paid @username 450k`** anywhere at the bottom of the group.
- **Mark spam / non-buyer (Auto-Learning Feedback Loop):** Tap **`❌`** → marks `False Positive` in `Leads`. Periodically run **GitHub Actions → Sync False Positives to Eval** to export those rows, scrub PII (`@handles`, phone numbers, emails, URLs), and open a PR updating `evals/golden_posts.json`.

