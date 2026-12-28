# Threads Lead Watcher (Official Meta API)

Config-driven Threads lead monitor using Meta's official `/v1.0/keyword_search` API, batched Gemini Flash intent filtering (with WIB date context), and per-business Telegram bots. Runs every 3 hours (06:00–02:00 WIB) on GitHub Actions with automatic 60-day token refresh and zero bot commits on `main`.

## How It Works
- **Fetch & deduplicate:** Queries Meta's official Threads Keyword Search API (`RECENT`, post-only, `skip_replies: true`) and deduplicates across all queries before calling AI.
- **Urgency & filtering:** Passes current WIB date/time and post timestamps to Gemini Flash in batches (up to 15 posts/call) with strict JSON schema output. Urgency has 2 levels only:
  - `🔴 URGENT`: today, tonight, `besok`/`tomorrow`, `lusa`/`day after tomorrow`, `dadakan`/`sameday`, or within the next 2 calendar days.
  - `🔵 LATER`: 3+ days away or no timeframe mentioned.
- **Silent on zero leads:** Sends Telegram alerts only when new leads are found.
- **Clean state persistence:** Seen post IDs are stored in GitHub Actions Cache (no automated commits cluttering `main`, and no workflow write-permission toggle needed).

## Setup Checklist

### 1. Meta Developer App & Long-Lived Token
1. Create a Meta app with the **Access the Threads API** use case at https://developers.facebook.com.
2. Add permissions: `threads_basic` and `threads_keyword_search`.
3. Under **App roles**, add a **public** Threads profile as a Threads Tester and accept the invite in the Threads app (keep it public so token refreshes extend permission access automatically).
4. Generate a short-lived user token (valid ~1 hour) and exchange it for a 60-day long-lived token:
   ```text
   https://graph.threads.com/access_token?grant_type=th_exchange_token&client_secret=<THREADS_APP_SECRET>&access_token=<SHORT_LIVED_TOKEN>
   ```
5. Submit `threads_keyword_search` for **App Review** (and Business Verification if prompted).
   - **Before approval:** `/keyword_search` returns only the connected account's own posts—use a test post on that account to verify the pipeline.
   - **After approval:** `/keyword_search` returns public posts across Threads automatically with no code changes.

### 2. GitHub Fine-Grained Token (for Auto-Refresh)
1. Go to GitHub **Settings -> Developer settings -> Personal access tokens -> Fine-grained tokens -> Generate new token**.
2. Restrict **Repository access** to **only this private repo**.
3. Under **Repository permissions**, set **Secrets** to **Read and write** (everything else No access).
4. Save the token as `GH_SECRETS_PAT` and set a calendar reminder before expiration.

### 3. GitHub Repository Secrets
Add these **5 secrets** under **Settings -> Secrets and variables -> Actions -> Secrets**:
- `THREADS_ACCESS_TOKEN` — 60-day long-lived Threads user token
- `GH_SECRETS_PAT` — fine-grained PAT from Step 2
- `GEMINI_API_KEY` — Google AI Studio API key
- `FLORIST_TELEGRAM_TOKEN` — florist Telegram bot token (from `@BotFather`)
- `FLORIST_TELEGRAM_CHAT_ID` — florist Telegram group/chat ID

Optional: To override the default Gemini model (`gemini-3.5-flash-lite`), add a plain-text **Variable** named `GEMINI_MODEL` under **Settings -> Secrets and variables -> Actions -> Variables**.

### 4. First Run
1. Run **Actions -> Threads Lead Watcher -> Run workflow** with `seed_only = true` to record existing posts without sending alerts.
2. Once your Threads token is >24 hours old, run **Actions -> Refresh Threads API Token -> Run workflow** once to verify `THREADS_ACCESS_TOKEN` updates cleanly.

## Expanding to Another Business Later (e.g., TWELF)
Zero Python code edits required:
1. Create a second Telegram bot & group, then add `TWELF_TELEGRAM_TOKEN` and `TWELF_TELEGRAM_CHAT_ID` to GitHub Secrets.
2. Uncomment those two env lines in `.github/workflows/threads-watch.yml`.
3. Add `prompts/twelf.txt` with café/mention filter rules (using `{{NOW_WIB}}` and `{{POSTS_JSON}}`).
4. Add `profiles/twelf.json` with `"enabled": true`, its own `queries`, optional `"ignore_usernames"`, and `"always_alert_terms": ["twelf", "twelf cafe"]` to bypass Gemini for exact brand mentions.
