# Threads Lead Watcher — Serverless Lead-to-Revenue Mini-CRM

Turn manual Threads scrolling for a local Jakarta / Tangerang florist into a **silent, zero-server, evaluated lead-to-sale pipeline** powered by Meta's official Threads Keyword Search API, Gemini intent filtering, Telegram instant alerts, and a Google Sheets Mini-CRM.

## Problem & Solution
- **Problem:** Local buyers on Threads frequently post urgent, slang-heavy requests (*"rekomen florist bsd yg bisa buket dadakan bsk"*), buried under competitor *Open PO* ads, job posts (*loker*), out-of-area requests, and keyword homonyms (*bunga bank*). Manually scrolling Threads misses time-sensitive buyers and provides zero visibility into which search keywords actually generate Rupiah.
- **Solution:** A zero-dependency Python 3.11+ pipeline on GitHub Actions that checks official Threads keyword search every **3 hours (06:00–02:00 WIB)**, deduplicates and filters intent with Gemini Flash, stays **100% silent** when zero qualified leads appear, alerts Telegram immediately for real buyers, logs every lead idempotently to Google Sheets with keyword-to-Rupiah attribution, and protects itself with an automated AI eval suite + daily dead-man heartbeat.

## Architecture
```mermaid
flowchart LR
    A[Meta Threads Official API<br/>06:00-02:00 WIB, every 3h] --> B[Dedup + Gemini Intent Filter<br/>Slang, Area, Urgency]
    B -->|0 qualified leads| C[Stay Silent]
    B -->|Qualified lead| D[Telegram Instant Alert]
    B -->|Idempotent POST| E[Google Sheets Mini-CRM<br/>Leads + Attribution]
    E -->|False Positives| F[Eval Golden Set<br/>44 Edge Cases]
    F --> G[GitHub Actions Eval Harness]
    H[Daily Healthcheck<br/>Stale Runs + 60-day Token Guard] --> D
```

## Engineering Highlights
- **Official API Compliance & Zero Infra:** Pure Python stdlib (`urllib.request`, zero pip packages, no Playwright/cookies/scraping). Runs entirely on GitHub Actions free tier with GitHub Actions Cache state (no automated git commit noise).
- **Idempotent Mini-CRM & Revenue Attribution:** Deterministic `lead_id` (`th_<post_id>`) prevents duplicate rows across retries. Google Sheets `Attribution` tab tracks `Total Leads`, `Urgent Leads`, `Paid Orders`, `Conversion Rate %`, `Total Revenue (Rp)`, `Avg Order Value (Rp)`, and `False Positive %` per keyword, area, and category.
- **Eval-Gated Prompt Engineering:** Production classifier ([`classifier.py`](classifier.py)) is imported directly by [`evals/run_eval.py`](evals/run_eval.py) against 44 anonymized Indonesian/code-mixed edge cases ([`evals/golden_posts.json`](evals/golden_posts.json)). Path-filtered CI (`.github/workflows/eval.yml`) blocks merges if **`URGENT` recall drops below 90%** and tracks `PASS → FAIL` regressions against [`evals/baseline.json`](evals/baseline.json).
- **Self-Monitoring Reliability Layer:** Daily dead-man heartbeat ([`.github/workflows/healthcheck.yml`](.github/workflows/healthcheck.yml)) alerts Telegram only if no watcher run succeeded in 24h, 2+ consecutive runs fail, or the 60-day Meta Threads token is approaching expiry (10-day warning + daily warnings `<= 5` days). Runtime exceptions send a single redacted alert with the GitHub Actions run link.
- **Domain Coverage (Florist Profile):** Homebase Citra (Jakarta Barat); covers Jakarta (`Jakbar`, `Jakut`/`PIK`, `Jaksel`, `Jakpus`, `Jaktim`), Tangerang (`Karawaci`, `Tangerang Kota`), and Tangsel (`BSD`, `Gading Serpong`, `Alam Sutera`, `Bintaro`) across bouquets, weddings/events, corporate florals, table arrangements/hampers, and workshops with strict 2-tier urgency (**URGENT** = today / *besok* / *lusa* / within 2 days vs. **NORMAL**).

## Evaluation Snapshot
> Real live baseline from [`gemini-3.5-flash-lite` run #52659706959](https://github.com/calvinvinnn/threads-watcher/actions/runs/52659706959) saved in [`evals/baseline.json`](evals/baseline.json) (evaluated on 44 synthetic Indonesian/code-mixed starter cases; latency is amortized per post across batch-5 requests).

| Metric | Live Baseline (`#52659706959`) | Notes / Gate |
|---|---|---|
| Dataset Size | `44` synthetic starter cases (`21` leads / `23` non-leads) | Expand over time via CRM `False Positive` loop |
| Lead Precision / Recall / F1 | `100.0%` / `100.0%` / `100.0%` (`TP=21, FP=0, TN=23, FN=0`) | Correctly rejected Bekasi/Depok boundaries & disguised ads |
| **URGENT Recall** | **`100.0%` (`11/11`)** | **`>= 90.0%` CI fail gate (PASS)** |
| Urgency Accuracy (among TPs) | `95.2%` (`20/21`) | 1 conservative over-escalation on 3-day date boundary (`adv-005`) |
| Area / Category Match Rate | `100.0%` / `90.5%` | Secondary extraction metrics among TPs |
| Avg / p95 Latency per Post | `422.6 ms` / `1250.0 ms` | Amortized per post (batch size 5) |
| Avg Tokens per Post | `228.2` input · `83.5` output | Set `GEMINI_*_USD_PER_1M` vars for cost/1k |

## Config & Setup Matrix

### GitHub Secrets (`Settings → Secrets and variables → Actions → Secrets`)
| Secret | Required? | Used By | Purpose |
|---|---|---|---|
| `THREADS_ACCESS_TOKEN` | Required | `threads-watch.yml` | 60-day long-lived Meta Threads user token (`threads_basic`, `threads_keyword_search`) |
| `GEMINI_API_KEY` | Required | `threads-watch.yml`, `eval.yml` | Google AI Studio API key |
| `FLORIST_TELEGRAM_TOKEN` | Required | `threads-watch.yml`, `healthcheck.yml` | Florist Telegram bot token (`@BotFather`) |
| `FLORIST_TELEGRAM_CHAT_ID` | Required | `threads-watch.yml`, `healthcheck.yml` | Target Telegram group/chat ID |
| `SHEETS_WEBHOOK_URL` | Optional | `threads-watch.yml`, `healthcheck.yml` | Deployed Apps Script Web App URL (skips CRM cleanly if unset) |
| `SHEETS_WEBHOOK_SECRET` | Optional | `threads-watch.yml`, `healthcheck.yml` | Shared secret matching Apps Script `WEBHOOK_SECRET` |

### GitHub Repository Variables (`Settings → Secrets and variables → Actions → Variables`)
| Variable | Required? | Default | Purpose |
|---|---|---|---|
| `THREADS_TOKEN_EXPIRES_AT` | Recommended | *(unset)* | ISO date `YYYY-MM-DD` for 60-day Meta token expiry alerts |
| `SHEETS_VIEW_URL` | Optional | *(unset)* | Normal Google Sheet URL appended as `Open CRM Sheet →` in Telegram alerts |
| `GEMINI_MODEL` | Optional | `gemini-3.5-flash-lite` | Override Gemini Flash model ID |
| `EVAL_MIN_URGENT_RECALL` | Optional | `0.90` | Minimum `URGENT` recall threshold for `eval.yml` CI gate |
| `MAX_HOURS_SINCE_SUCCESS` | Optional | `24` | Healthcheck staleness threshold (hours) |
| `MAX_CONSECUTIVE_FAILURES` | Optional | `2` | Healthcheck consecutive failure alert threshold |
| `GEMINI_INPUT_USD_PER_1M` | Optional | *(unset)* | Optional input token price for eval cost/1k calculation |
| `GEMINI_OUTPUT_USD_PER_1M` | Optional | *(unset)* | Optional output token price for eval cost/1k calculation |

## Quick Setup
1. **Meta Threads API:** Create a Meta app with **Access the Threads API** (`threads_basic` + `threads_keyword_search`), add a public Threads Tester, exchange for a 60-day token, and save `THREADS_ACCESS_TOKEN` + `THREADS_TOKEN_EXPIRES_AT`. *(Before Meta App Review approval, `/keyword_search` returns only your own account's posts; public posts flow automatically once approved.)*
2. **Google Sheets Mini-CRM (optional, 5 min):** Follow [`integrations/google_sheets/SETUP.md`](integrations/google_sheets/SETUP.md) to paste [`Code.gs`](integrations/google_sheets/Code.gs), run `setupSheet()`, deploy as a Web App, and set `SHEETS_WEBHOOK_URL` + `SHEETS_WEBHOOK_SECRET`.
3. **First Seed Run:** Run **Actions → Threads Lead Watcher → Run workflow** with `seed_only = true` to record baseline post IDs silently.
4. **60-Day Token Renewal:** Follow [`docs/RUNBOOK.md`](docs/RUNBOOK.md) when the healthcheck reminds you at 10 days / `<= 5` days remaining.

## Local Verification & Eval Commands
```bash
# Run all unit tests offline (zero external dependencies)
python3 -m unittest discover -s tests -v

# Dry-run watcher locally (zero secrets required; confirms clean fallback when Sheets is unset)
python3 watch_threads.py --dry-run

# Offline eval schema + scoring verification
python3 evals/run_eval.py --mock

# First live eval run + save baseline (requires GEMINI_API_KEY in local shell)
GEMINI_API_KEY="..." python3 evals/run_eval.py --save-baseline
```

## Multi-Brand Configurability
The watcher is fully config-driven across `profiles/*.json` and `prompts/*.txt`. Adding a separate business later (e.g., a café brand with its own Telegram bot, queries, and exact brand-mention `always_alert_terms`) requires adding a new profile JSON, prompt file, and 2 Telegram env mappings in `.github/workflows/threads-watch.yml`—with zero changes to core Python logic.
