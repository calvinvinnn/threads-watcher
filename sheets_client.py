from datetime import datetime
import json
import re
import time
from urllib.error import URLError

from classifier import (
    WIB_TZ,
    format_wib_sheet_timestamp,
    http_request,
    make_lead_id,
    normalize_urgency_tier,
    redact_secrets,
)

DEFAULT_SHEETS_TIMEOUT = 12
DEFAULT_SHEETS_RETRIES = 2
MAX_SNIPPET_LEN = 240


def truncate_snippet(text: str, max_len: int = MAX_SNIPPET_LEN) -> str:
    clean = re.sub(r"\s+", " ", str(text or "").strip())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


def format_confidence(raw) -> float | str:
    if raw is None or raw == "":
        return ""
    try:
        val = float(raw)
        if 0.0 <= val <= 1.0:
            return round(val, 3)
    except (TypeError, ValueError):
        pass
    return ""


def build_lead_payload(
    *,
    profile_id: str,
    post: dict,
    result: dict,
    detected_at: datetime | None = None,
    keyword_source: str = "",
) -> dict:
    """Build an idempotent CRM row payload matching the Leads sheet schema."""
    now_dt = detected_at or datetime.now(WIB_TZ)
    post_id = str(post.get("id") or "").strip()
    post_url = str(post.get("permalink") or "").strip()
    lead_id = make_lead_id(post_id, post_url)
    kw = str(keyword_source or post.get("_keyword_source") or "").strip()

    return {
        "type": "lead",
        "profile_id": str(profile_id or "").strip(),
        "lead_id": lead_id,
        "detected_at_wib": format_wib_sheet_timestamp(now_dt),
        "post_url": post_url,
        "post_snippet": truncate_snippet(str(post.get("text") or ""), MAX_SNIPPET_LEN),
        "keyword_source": kw,
        "category": str(result.get("category") or "").strip(),
        "area_detected": str(result.get("area") or "").strip(),
        "urgency_tier": normalize_urgency_tier(result.get("urgency")),
        "confidence": format_confidence(result.get("confidence")),
        "reason": str(result.get("reason") or "").strip()[:200],
        "status": "New",
    }


def post_webhook(
    webhook_url: str,
    webhook_secret: str,
    payload: dict,
    *,
    dry_run: bool = False,
    timeout: int = DEFAULT_SHEETS_TIMEOUT,
    max_retries: int = DEFAULT_SHEETS_RETRIES,
    http_fn=None,
) -> tuple[bool, str, str]:
    """Send payload to Google Apps Script Web App with short timeout & bounded retries.

    Never raises; returns (ok, status_label, safe_detail) so CRM errors never block Telegram.
    """
    url = str(webhook_url or "").strip()
    secret = str(webhook_secret or "").strip()
    if not url:
        return False, "skipped", "SHEETS_WEBHOOK_URL not configured"

    if dry_run:
        lead_id = payload.get("lead_id", payload.get("type", "event"))
        print(f"[sheets] dry-run: would POST {payload.get('type', 'lead')} ({lead_id})")
        return True, "dry_run", "dry-run mode"

    requester = http_fn or http_request
    wire_payload = dict(payload)
    if secret:
        wire_payload["secret"] = secret

    last_error = ""
    for attempt in range(max_retries + 1):
        try:
            status, body = requester(
                "POST",
                url,
                json_body=wire_payload,
                timeout=timeout,
            )
            if 200 <= status < 300:
                try:
                    parsed = json.loads(body) if body else {}
                except ValueError:
                    parsed = {}
                if parsed.get("ok") is False:
                    err = redact_secrets(str(parsed.get("error") or body[:160]), (secret, url))
                    return False, "rejected", err
                return True, str(parsed.get("status") or "ok"), ""

            safe_body = redact_secrets(body[:160], (secret, url))
            last_error = f"HTTP {status}: {safe_body}"
            if status >= 500 and attempt < max_retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            return False, "error", last_error
        except (URLError, TimeoutError, OSError, Exception) as exc:
            last_error = redact_secrets(str(exc), (secret, url))
            if attempt < max_retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            return False, "error", last_error

    return False, "error", last_error


def log_lead(
    webhook_url: str,
    webhook_secret: str,
    *,
    profile_id: str,
    post: dict,
    result: dict,
    detected_at: datetime | None = None,
    keyword_source: str = "",
    dry_run: bool = False,
    http_fn=None,
) -> tuple[bool, str, str]:
    payload = build_lead_payload(
        profile_id=profile_id,
        post=post,
        result=result,
        detected_at=detected_at,
        keyword_source=keyword_source,
    )
    return post_webhook(
        webhook_url,
        webhook_secret,
        payload,
        dry_run=dry_run,
        http_fn=http_fn,
    )


def log_health_event(
    webhook_url: str,
    webhook_secret: str,
    *,
    source: str,
    status: str,
    details: str,
    checked_at: datetime | None = None,
    dry_run: bool = False,
    http_fn=None,
) -> tuple[bool, str, str]:
    now_dt = checked_at or datetime.now(WIB_TZ)
    payload = {
        "type": "health",
        "checked_at_wib": format_wib_sheet_timestamp(now_dt),
        "source": str(source or "healthcheck").strip(),
        "status": str(status or "ok").strip(),
        "details": redact_secrets(str(details or "").strip()[:300]),
    }
    return post_webhook(
        webhook_url,
        webhook_secret,
        payload,
        dry_run=dry_run,
        http_fn=http_fn,
    )
