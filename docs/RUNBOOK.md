# Operational Runbook

## 1. 60-Day Meta Threads Token Renewal
Long-lived Meta Threads user tokens expire after **60 days** and can be refreshed anytime once they are at least 24 hours old and still unexpired.

> Always double-check the exact endpoint & query parameters against [Meta's official Threads Long-Lived Access Tokens docs](https://developers.facebook.com/documentation/threads/get-started/long-lived-tokens) in case Meta updates API versions.

### Manual Renewal Steps (Zero Elevated PAT Required)
1. Call Meta's official refresh endpoint with your current unexpired long-lived token:
   ```bash
   curl -sG "https://graph.threads.com/refresh_access_token" \
     --data-urlencode "grant_type=th_refresh_token" \
     --data-urlencode "access_token=$THREADS_ACCESS_TOKEN"
   ```
   *(You should receive JSON with a new `access_token` and `expires_in` in seconds, typically `5184000` = 60 days.)*
2. Update GitHub Secret **`THREADS_ACCESS_TOKEN`** under **Settings → Secrets and variables → Actions → Secrets**.
3. Update GitHub Repository Variable **`THREADS_TOKEN_EXPIRES_AT`** (`YYYY-MM-DD`, today + 60 days) under **Settings → Secrets and variables → Actions → Variables**.
4. Run **Actions → Daily Healthcheck & Token Guard → Run workflow** to confirm `days_remaining` resets cleanly.

*(If you also use `.github/workflows/refresh-token.yml` with `GH_SECRETS_PAT`, remember to still keep `THREADS_TOKEN_EXPIRES_AT` updated or rely on manual renewal above if you prefer zero elevated PATs.)*

---

## 2. Responding to Alert Messages

| Telegram Alert | Likely Cause | Action |
|---|---|---|
| `Threads token expired or invalid (code 190)` | Token expired or revoked | Generate/refresh token via Meta Graph API Explorer, update `THREADS_ACCESS_TOKEN` and `THREADS_TOKEN_EXPIRES_AT`. |
| `Threads API permission denied` | Missing `threads_keyword_search` scope or App Review pending | Re-generate token with `threads_basic` + `threads_keyword_search` scopes; verify App Review status. |
| `repeated Gemini classification failures` | Gemini quota/429 or model deprecation | Check the linked GitHub Actions log; override `GEMINI_MODEL` variable if needed. |
| `No successful watcher run in the last 24h` | Workflow disabled, quota issue, or Meta outage | Click the run link in the alert, inspect logs, and re-run once fixed. |
| `Meta Threads token expires in X day(s)` | 60-day token approaching expiry | Follow Section 1 above. |

---

## 3. False Positive → Eval Feedback Loop
1. In the Google Sheet **`Leads`** tab, change any misclassified row's **`status`** to **`False Positive`**.
2. Periodically review `False Positive` rows (the **`Attribution`** tab tracks `False Positive %` per keyword).
3. Anonymize the post text (remove usernames, phone numbers, and PII) and append it to `evals/golden_posts.json` with `expected_is_lead: false`.
4. Tighten `prompts/florist.txt` and run:
   ```bash
   python3 evals/run_eval.py --baseline evals/baseline.json
   ```
5. Verify zero `PASS → FAIL` regressions and `URGENT` recall stays `>= 90%`, then save the new baseline with `--save-baseline`.
