#!/usr/bin/env python3
"""Daily dead-man heartbeat check for watcher staleness and 60-day Meta token expiry."""

from datetime import date, datetime, timezone
import html
import json
import os
import sys
from urllib.error import URLError

from classifier import WIB_TZ, http_request, redact_secrets
import sheets_client
from watch_threads import send_telegram

GITHUB_API_BASE = "https://api.github.com"
DEFAULT_WATCHER_WORKFLOW = "threads-watch.yml"
DEFAULT_MAX_HOURS_SINCE_SUCCESS = 24.0
DEFAULT_MAX_CONSECUTIVE_FAILURES = 2


def parse_iso_utc(raw: str) -> datetime | None:
    clean = str(raw or "").strip()
    if not clean:
        return None
    try:
        return datetime.fromisoformat(clean.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def evaluate_watcher_runs(
    runs: list[dict],
    now_utc: datetime,
    *,
    max_hours_since_success: float = DEFAULT_MAX_HOURS_SINCE_SUCCESS,
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES,
) -> dict:
    """Evaluate recent completed workflow runs for staleness or consecutive failures."""
    completed = [r for r in runs if str(r.get("status") or "").lower() == "completed"]
    completed.sort(
        key=lambda r: parse_iso_utc(r.get("updated_at") or r.get("created_at") or "")
        or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )

    latest_run_url = str(completed[0].get("html_url") or "") if completed else ""
    consecutive_failures = 0
    for run in completed:
        conclusion = str(run.get("conclusion") or "").lower()
        if conclusion in {"failure", "timed_out"}:
            consecutive_failures += 1
        elif conclusion == "success":
            break
        else:
            # Skip cancelled/skipped runs without resetting or incrementing failure streak
            continue

    last_success_dt: datetime | None = None
    for run in completed:
        if str(run.get("conclusion") or "").lower() == "success":
            last_success_dt = parse_iso_utc(run.get("updated_at") or run.get("created_at") or "")
            if last_success_dt is not None:
                break

    hours_since_success: float | None = None
    if last_success_dt is not None:
        hours_since_success = round((now_utc - last_success_dt).total_seconds() / 3600.0, 2)

    reasons: list[str] = []
    if last_success_dt is None:
        reasons.append(f"No successful watcher run found in recent history (threshold: {max_hours_since_success:g}h).")
    elif hours_since_success is not None and hours_since_success > max_hours_since_success:
        reasons.append(
            f"No successful watcher run in the last {hours_since_success:.1f}h "
            f"(threshold: {max_hours_since_success:g}h)."
        )

    if consecutive_failures >= max_consecutive_failures:
        reasons.append(
            f"Last {consecutive_failures} completed watcher runs failed/timed out "
            f"(threshold: {max_consecutive_failures})."
        )

    return {
        "healthy": len(reasons) == 0,
        "should_alert": len(reasons) > 0,
        "reasons": reasons,
        "hours_since_success": hours_since_success,
        "consecutive_failures": consecutive_failures,
        "latest_run_url": latest_run_url,
    }


def evaluate_token_expiry(
    expires_at_str: str,
    today_wib: date,
) -> dict:
    """Evaluate 60-day Meta Threads token expiry date (YYYY-MM-DD).

    Alert policy:
      - Unset: silent (log-only, no daily Telegram spam)
      - days_remaining > 10: silent
      - days_remaining == 10: alert once
      - 6..9 days remaining: silent
      - 1..5 days remaining: daily warning
      - <= 0 days remaining: daily urgent expired alert
    """
    clean = str(expires_at_str or "").strip()
    if not clean:
        return {
            "status": "unset",
            "days_remaining": None,
            "should_alert": False,
            "message": "THREADS_TOKEN_EXPIRES_AT repository variable is not set (set YYYY-MM-DD to enable 60-day expiry alerts).",
        }

    try:
        expiry_date = date.fromisoformat(clean)
    except ValueError:
        return {
            "status": "invalid",
            "days_remaining": None,
            "should_alert": True,
            "message": (
                f"THREADS_TOKEN_EXPIRES_AT has invalid date format '{clean}'. "
                "Update the repository variable to YYYY-MM-DD."
            ),
        }

    days_remaining = (expiry_date - today_wib).days
    if days_remaining <= 0:
        return {
            "status": "expired",
            "days_remaining": days_remaining,
            "should_alert": True,
            "message": (
                f"URGENT: Meta Threads token expired ({abs(days_remaining)}d ago, date {clean}). "
                "Refresh THREADS_ACCESS_TOKEN and update THREADS_TOKEN_EXPIRES_AT immediately."
            ),
        }
    if days_remaining <= 5:
        return {
            "status": "warning_soon",
            "days_remaining": days_remaining,
            "should_alert": True,
            "message": (
                f"Meta Threads token expires in {days_remaining} day(s) ({clean}). "
                "Refresh THREADS_ACCESS_TOKEN and update THREADS_TOKEN_EXPIRES_AT."
            ),
        }
    if days_remaining == 10:
        return {
            "status": "warning_10d",
            "days_remaining": days_remaining,
            "should_alert": True,
            "message": (
                f"Meta Threads token expires in 10 days ({clean}). "
                "Plan to refresh THREADS_ACCESS_TOKEN and update THREADS_TOKEN_EXPIRES_AT."
            ),
        }
    return {
        "status": "ok",
        "days_remaining": days_remaining,
        "should_alert": False,
        "message": f"Meta Threads token healthy ({days_remaining} days remaining until {clean}).",
    }


def fetch_workflow_runs(
    github_repo: str,
    github_token: str,
    workflow_file: str = DEFAULT_WATCHER_WORKFLOW,
    *,
    http_fn=None,
) -> tuple[list[dict], str]:
    requester = http_fn or http_request
    url = f"{GITHUB_API_BASE}/repos/{github_repo}/actions/workflows/{workflow_file}/runs"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"
    try:
        status, body = requester(
            "GET",
            url,
            params={"per_page": 15, "status": "completed"},
            headers=headers,
            timeout=20,
        )
    except (URLError, TimeoutError, OSError) as exc:
        return [], redact_secrets(str(exc), (github_token,))

    if status != 200:
        return [], f"GitHub API HTTP {status}: {redact_secrets(body[:200], (github_token,))}"

    data = json.loads(body) if body else {}
    return data.get("workflow_runs", []), ""


def build_health_alert_html(watcher_eval: dict, token_eval: dict, repo: str) -> str:
    lines = [f"⚠️ <b>threads-watcher healthcheck ({html.escape(repo)})</b>"]
    if watcher_eval.get("should_alert"):
        for reason in watcher_eval.get("reasons", []):
            lines.append(f"• {html.escape(reason)}")
        if watcher_eval.get("latest_run_url"):
            url = html.escape(str(watcher_eval["latest_run_url"]), quote=True)
            lines.append(f'• <a href="{url}">Inspect latest watcher run →</a>')
    if token_eval.get("should_alert"):
        lines.append(f"• {html.escape(token_eval['message'])}")
    return "\n".join(lines)


def main() -> int:
    github_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    github_token = os.environ.get("GITHUB_TOKEN", "").strip()
    workflow_file = os.environ.get("WATCHER_WORKFLOW_FILE", DEFAULT_WATCHER_WORKFLOW).strip()
    max_hours = float(os.environ.get("MAX_HOURS_SINCE_SUCCESS", str(DEFAULT_MAX_HOURS_SINCE_SUCCESS)))
    max_failures = int(os.environ.get("MAX_CONSECUTIVE_FAILURES", str(DEFAULT_MAX_CONSECUTIVE_FAILURES)))
    token_expires_at = os.environ.get("THREADS_TOKEN_EXPIRES_AT", "").strip()

    tg_token = os.environ.get("FLORIST_TELEGRAM_TOKEN", "").strip()
    tg_chat_id = os.environ.get("FLORIST_TELEGRAM_CHAT_ID", "").strip()
    sheets_url = os.environ.get("SHEETS_WEBHOOK_URL", "").strip()
    sheets_secret = os.environ.get("SHEETS_WEBHOOK_SECRET", "").strip()
    dry_run = os.environ.get("DRY_RUN", "").strip().lower() in {"1", "true", "yes"}
    all_secrets = (github_token, tg_token, sheets_secret)

    now_utc = datetime.now(timezone.utc)
    now_wib = now_utc.astimezone(WIB_TZ)

    # 1. Watcher stale-run & consecutive-failure check
    if github_repo and github_token:
        runs, api_err = fetch_workflow_runs(github_repo, github_token, workflow_file)
        if api_err:
            watcher_eval = {
                "healthy": False,
                "should_alert": True,
                "reasons": [f"Could not query GitHub Actions API: {api_err}"],
                "hours_since_success": None,
                "consecutive_failures": 0,
                "latest_run_url": "",
            }
        else:
            watcher_eval = evaluate_watcher_runs(
                runs,
                now_utc,
                max_hours_since_success=max_hours,
                max_consecutive_failures=max_failures,
            )
    else:
        watcher_eval = {
            "healthy": True,
            "should_alert": False,
            "reasons": ["Skipped Actions API check (GITHUB_REPOSITORY / GITHUB_TOKEN unset)."],
            "hours_since_success": None,
            "consecutive_failures": 0,
            "latest_run_url": "",
        }

    # 2. 60-day Meta Threads token expiry guard
    token_eval = evaluate_token_expiry(token_expires_at, now_wib.date())

    summary_lines = [
        "## Daily Healthcheck Summary",
        f"- **Checked (WIB):** {now_wib.strftime('%Y-%m-%d %H:%M WIB')}",
        f"- **Watcher Status:** {'Healthy' if watcher_eval['healthy'] else 'ALERT'} "
        f"(hours_since_success={watcher_eval['hours_since_success']}, "
        f"consecutive_failures={watcher_eval['consecutive_failures']})",
        f"- **Meta Token Status:** `{token_eval['status']}` — {token_eval['message']}",
    ]
    if watcher_eval["reasons"]:
        for r in watcher_eval["reasons"]:
            summary_lines.append(f"  - {r}")
    summary_text = "\n".join(summary_lines)
    print(summary_text)

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as fh:
            fh.write(summary_text + "\n")

    # 3. Alert Telegram ONLY when an issue is detected
    should_alert = watcher_eval["should_alert"] or token_eval["should_alert"]
    if should_alert:
        alert_html = build_health_alert_html(watcher_eval, token_eval, github_repo or "threads-watcher")
        if dry_run or not tg_token or not tg_chat_id:
            print("[healthcheck] Alert (not sent — dry_run or Telegram unset):\n" + alert_html)
        else:
            try:
                send_telegram(tg_token, tg_chat_id, alert_html)
                print("[healthcheck] Sent Telegram health alert.")
            except Exception as exc:
                print(
                    f"[healthcheck] Failed to send Telegram alert: {redact_secrets(str(exc), all_secrets)}",
                    file=sys.stderr,
                )
    else:
        print("[healthcheck] All checks healthy; staying silent on Telegram.")

    # 4. Optional SystemHealth tab log if Google Sheets webhook is configured
    if sheets_url:
        health_status = "alert" if should_alert else "ok"
        detail_parts = list(watcher_eval.get("reasons") or [])
        detail_parts.append(token_eval["message"])
        ok, status_label, err = sheets_client.log_health_event(
            sheets_url,
            sheets_secret,
            source="daily-healthcheck",
            status=health_status,
            details=" | ".join(detail_parts),
            checked_at=now_wib,
            dry_run=dry_run,
        )
        if not ok:
            print(f"[healthcheck] Sheets SystemHealth log failed ({status_label}): {err}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
