import argparse
from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import URLError

import apify_source
import classifier
from classifier import (
    DEFAULT_GEMINI_MODEL,
    GEMINI_API_BASE,
    GEMINI_BATCH_SIZE,
    GEMINI_RESPONSE_SCHEMA,
    MAX_GEMINI_RETRIES,
    WIB_TZ,
    format_wib_timestamp,
    http_request,
    make_lead_id,
    normalize_urgency_tier,
    redact_secrets,
)
import sheets_client

THREADS_SEARCH_URL = "https://graph.threads.com/v1.0/keyword_search"
TELEGRAM_API_BASE = "https://api.telegram.org"

PROFILES_DIR = Path("profiles")
STATE_DIR = Path("state")

MIN_THREADS_SINCE = 1688540400  # Meta's documented floor (July 5, 2023 UTC)
OVERLAP_SECONDS = 1800          # 30-min overlap to catch slightly delayed indexing
MAX_SEEN_IDS = 1500
MAX_CONSECUTIVE_GEMINI_ERRORS = 2


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def github_run_url() -> str:
    server = os.environ.get("GITHUB_SERVER_URL", "").strip().rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip().strip("/")
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return ""


def build_lead_reply_markup(lead_id: str, mode: str = "crm") -> dict | None:
    """Build 1-tap inline buttons for Telegram lead alerts (<=64 byte callback_data)."""
    clean_mode = str(mode or "crm").strip().lower()
    if clean_mode == "none":
        return None
    short_id = str(lead_id or "").strip()[:48]
    if clean_mode == "claim_only":
        return {
            "inline_keyboard": [
                [{"text": "Claim", "callback_data": f"claim_only:{short_id}"}]
            ]
        }
    if clean_mode == "spam_only":
        return {
            "inline_keyboard": [
                [{"text": "❌", "callback_data": f"spam:{short_id}"}]
            ]
        }
    return {
        "inline_keyboard": [
            [
                {"text": "Claim", "callback_data": f"claim:{short_id}"},
                {"text": "Paid", "callback_data": f"paid:{short_id}"},
                {"text": "❌", "callback_data": f"spam:{short_id}"},
            ]
        ]
    }


def send_telegram(
    token: str,
    chat_id: str,
    html_message: str,
    *,
    reply_markup: dict | None = None,
) -> None:
    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    body_payload: dict = {
        "chat_id": chat_id,
        "text": html_message,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    if reply_markup:
        body_payload["reply_markup"] = reply_markup

    status, body = http_request(
        "POST",
        url,
        json_body=body_payload,
        timeout=20,
    )
    if status < 200 or status >= 300:
        safe_body = redact_secrets(body[:200], (token,))
        raise RuntimeError(f"Telegram HTTP {status}: {safe_body}")


def send_runtime_error_alert(
    tg_token: str,
    tg_chat_id: str,
    category: str,
    detail: str = "",
    *,
    secrets: tuple[str, ...] = (),
    dry_run: bool = False,
) -> None:
    """Send one concise redacted runtime error alert to Telegram without leaking secrets."""
    safe_category = html.escape(redact_secrets(category, secrets))
    safe_detail = html.escape(redact_secrets(detail, secrets)[:200])
    run_url = github_run_url()

    lines = [f"⚠️ <b>threads-watcher failed:</b> {safe_category}"]
    if safe_detail:
        lines.append(safe_detail)
    if run_url:
        lines.append(f'<a href="{html.escape(run_url, quote=True)}">View GitHub Actions run →</a>')
    message = "\n".join(lines)

    if dry_run or not tg_token or not tg_chat_id:
        print(f"[alert] {redact_secrets(category, secrets)}: {redact_secrets(detail, secrets)[:200]}")
        return
    try:
        send_telegram(tg_token, tg_chat_id, message)
    except Exception as exc:
        print(f"[alert] Failed to send Telegram error alert: {redact_secrets(str(exc), secrets)}")


def load_state(profile_id: str, state_dir: Path = STATE_DIR) -> dict:
    path = state_dir / f"{profile_id}.json"
    if not path.exists():
        return {"last_run_unix": 0, "seen_ids": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        "last_run_unix": int(data.get("last_run_unix", 0)),
        "seen_ids": [str(x) for x in data.get("seen_ids", [])],
    }


def save_state(
    profile_id: str,
    last_run_unix: int,
    seen_ids: list[str],
    state_dir: Path = STATE_DIR,
) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / f"{profile_id}.json"
    payload = {
        "last_run_unix": int(last_run_unix),
        "seen_ids": seen_ids[-MAX_SEEN_IDS:],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def search_threads(
    access_token: str,
    query: str,
    since_unix: int,
    search_type: str = "RECENT",
    search_mode: str = "KEYWORD",
    limit: int = 50,
) -> tuple[list[dict], dict | None]:
    """Call Meta's official /keyword_search endpoint. Returns (posts, error_dict)."""
    params = {
        "q": query,
        "search_type": search_type,
        "search_mode": search_mode,
        "since": max(int(since_unix), MIN_THREADS_SINCE),
        "limit": max(1, min(int(limit), 100)),
        "fields": "id,text,media_type,permalink,timestamp,username,has_replies,is_quote_post,is_reply",
        "access_token": access_token,
    }
    try:
        status, text = http_request("GET", THREADS_SEARCH_URL, params=params, timeout=25)
    except (URLError, TimeoutError, OSError) as exc:
        return [], {"message": redact_secrets(str(exc), (access_token,))}
    try:
        body = json.loads(text) if text else {}
    except ValueError:
        body = {}
    if status != 200 or "error" in body:
        err = body.get("error") or {
            "http_status": status,
            "message": f"HTTP {status}",
            "body": redact_secrets(text[:300], (access_token,)),
        }
        if isinstance(err, dict):
            err.setdefault("http_status", status)
            if "message" in err:
                err["message"] = redact_secrets(str(err["message"]), (access_token,))
        return [], err
    return body.get("data", []), None


def search_threads_apify(
    apify_token: str,
    queries: list[str],
    since_unix: int,
    *,
    actor_id: str = apify_source.DEFAULT_APIFY_ACTOR,
    limit_per_query: int = 9,
    search_sort: str = "recent",
    max_total_charge_usd: float = apify_source.DEFAULT_MAX_CHARGE_USD,
) -> tuple[list[dict], dict | None]:
    """Delegates to pluggable Apify adapter (passing module http_request for testability)."""
    return apify_source.search_threads_apify(
        apify_token,
        queries,
        since_unix,
        actor_id=actor_id,
        limit_per_query=limit_per_query,
        search_sort=search_sort,
        max_total_charge_usd=max_total_charge_usd,
        http_fn=http_request,
    )


def matches_always_alert(post_text: str, terms: list[str]) -> str | None:
    """Whole-word match for exact brand/keyword triggers that bypass Gemini."""
    lower = post_text.lower()
    for term in terms:
        clean = str(term).strip().lower()
        if clean and re.search(rf"\b{re.escape(clean)}\b", lower):
            return str(term).strip()
    return None


def matches_excluded_term(post_text: str, terms: list[str]) -> str | None:
    """Case-insensitive substring match for optional low-cost pre-filtering."""
    lower = post_text.lower()
    for term in terms:
        clean = str(term).strip().lower()
        if clean and clean in lower:
            return str(term).strip()
    return None


def classify_batch(
    api_key: str,
    model: str,
    prompt_template: str,
    posts: list[dict],
    now_wib: datetime,
) -> dict[str, dict] | None:
    """Delegates to shared production classifier (passing module http_request for testability)."""
    return classifier.classify_batch(
        api_key,
        model,
        prompt_template,
        posts,
        now_wib,
        http_fn=http_request,
    )


def build_sample_posts(now_dt: datetime) -> list[dict]:
    """Generate 3 realistic Indonesian florist sample posts for end-to-end testing."""
    iso_now = now_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
    return [
        {
            "id": "sample_urgent_1",
            "username": "sample_buyer_pik",
            "timestamp": iso_now,
            "is_reply": False,
            "permalink": "https://www.threads.com",
            "_keyword_source": "florist pik",
            "text": (
                "Guys rekomendasi florist daerah PIK atau Jakbar dong, "
                "butuh buket bunga fresh buat anniversary besok sore, dadakan banget 😭"
            ),
        },
        {
            "id": "sample_later_2",
            "username": "sample_bride_bsd",
            "timestamp": iso_now,
            "is_reply": False,
            "permalink": "https://www.threads.com",
            "_keyword_source": "florist bsd",
            "text": (
                "Lagi cari vendor florist buat dekor bunga intimate wedding "
                "bulan depan di daerah BSD / Gading Serpong, ada rekomen?"
            ),
        },
        {
            "id": "sample_promo_3",
            "username": "sample_florist_shop",
            "timestamp": iso_now,
            "is_reply": False,
            "permalink": "https://www.threads.com",
            "_keyword_source": "buket bunga jakarta",
            "text": (
                "OPEN PO buket wisuda & fresh flower Jakarta Barat! "
                "Ready stock hari ini, DM to order untuk price list ya kak 🌸✨"
            ),
        },
    ]


def format_alert(
    profile_name: str,
    result: dict,
    post: dict,
    *,
    is_test: bool = False,
    keyword_source: str = "",
    sheets_view_url: str = "",
    include_lead_id: bool = False,
    tag_labels: dict | None = None,
) -> str:
    urgency_tier = normalize_urgency_tier(result.get("urgency"))
    is_urgent = urgency_tier == "URGENT"
    if isinstance(tag_labels, dict):
        tag_text = str(
            tag_labels.get("urgent", "")
            if is_urgent
            else tag_labels.get("later", tag_labels.get("normal", ""))
        ).strip()
    else:
        tag_text = "🔴 URGENT" if is_urgent else ""

    area = html.escape(str(result.get("area") or "").strip())
    username = html.escape(str(post.get("username") or "").strip())
    posted_wib = html.escape(format_wib_timestamp(post.get("timestamp", "")))
    kw_clean = html.escape(str(keyword_source or post.get("_keyword_source") or "").strip())
    post_id = str(post.get("id") or "").strip()
    permalink_raw = str(post.get("permalink") or "").strip()
    show_lead_id = include_lead_id or bool(str(sheets_view_url or "").strip())
    lead_id = (
        html.escape(make_lead_id(post_id, permalink_raw))
        if (show_lead_id and (post_id or permalink_raw))
        else ""
    )
    text_clean = re.sub(r"\n{3,}", "\n\n", str(post.get("text") or "").strip())[:500]
    sheet_url_raw = str(sheets_view_url or "").strip()

    lines: list[str] = []
    if is_test:
        lines.append("<b>🧪 TEST</b>")
    if tag_text:
        lines.append(f"<b>Tag:</b> {html.escape(tag_text)}")
    if area:
        lines.append(f"<b>Area:</b> {area}")
    if posted_wib:
        lines.append(f"<b>Time &amp; Date:</b> {posted_wib}")
    if kw_clean:
        lines.append(f"<b>Keyword:</b> {kw_clean}")
    if lead_id:
        lines.append(f"<b>Lead ID:</b> <code>{lead_id}</code>")

    if lines:
        lines.append("")
    lines.append("<b>Post:</b>")
    lines.append(html.escape(text_clean))

    link_parts: list[str] = []
    if permalink_raw:
        permalink = html.escape(permalink_raw, quote=True)
        link_label = f"Open post (@{username}) →" if username else "Open post →"
        link_parts.append(f'<a href="{permalink}">{link_label}</a>')
    if sheet_url_raw:
        safe_sheet_url = html.escape(sheet_url_raw, quote=True)
        link_parts.append(f'<a href="{safe_sheet_url}">Open CRM Sheet →</a>')
    if link_parts:
        lines.extend(["", " · ".join(link_parts)])
    return "\n".join(lines)


def _log_lead_to_sheets(
    *,
    profile_id: str,
    post: dict,
    result: dict,
    now_dt: datetime,
    sheets_webhook_url: str,
    sheets_webhook_secret: str,
    dry_run: bool,
    sheets_disabled_logged: list[bool],
) -> bool:
    """Optionally log a qualified lead to Google Sheets without ever blocking Telegram alerts."""
    if not sheets_webhook_url:
        if not sheets_disabled_logged[0]:
            print(f"[{profile_id}] SHEETS_WEBHOOK_URL not set; skipping Google Sheets CRM logging.")
            sheets_disabled_logged[0] = True
        return False

    ok, status_label, detail = sheets_client.log_lead(
        sheets_webhook_url,
        sheets_webhook_secret,
        profile_id=profile_id,
        post=post,
        result=result,
        detected_at=now_dt,
        keyword_source=str(post.get("_keyword_source") or ""),
        dry_run=dry_run,
    )
    if not ok:
        print(f"[{profile_id}] Sheets logging failed ({status_label}): {detail}")
    return ok


def resolve_data_source(profile: dict) -> str:
    override = os.environ.get("DATA_SOURCE", "").strip().lower()
    if override:
        return override
    return str(profile.get("data_source") or "meta").strip().lower()


def run_profile(
    profile: dict,
    threads_token: str,
    gemini_api_key: str,
    gemini_model: str,
    seed_only: bool = False,
    test_sample: bool = False,
    dry_run: bool = False,
    sheets_webhook_url: str = "",
    sheets_webhook_secret: str = "",
    sheets_view_url: str = "",
    state_dir: Path = STATE_DIR,
    apify_token: str = "",
) -> int:
    profile_id = profile["id"]
    profile_name = profile.get("name", profile_id)
    data_source = resolve_data_source(profile)
    tg_token = os.environ.get(profile["telegram_token_env"], "").strip()
    tg_chat_id = os.environ.get(profile["telegram_chat_id_env"], "").strip()
    all_secrets = (
        threads_token,
        apify_token,
        gemini_api_key,
        tg_token,
        sheets_webhook_secret,
    )

    if not dry_run and (not tg_token or not tg_chat_id):
        print(
            f"[{profile_id}] Missing Telegram secrets "
            f"({profile['telegram_token_env']} / {profile['telegram_chat_id_env']})."
        )
        return 1

    prompt_template = Path(profile["prompt_file"]).read_text(encoding="utf-8")
    state = (
        load_state(profile_id, state_dir=state_dir)
        if (not test_sample and not dry_run)
        else {"last_run_unix": 0, "seen_ids": []}
    )
    seen_ids = state["seen_ids"]
    seen_set = set(seen_ids)

    now_dt = datetime.now(WIB_TZ)
    now_unix = int(now_dt.timestamp())
    override_lookback_raw = os.environ.get("LOOKBACK_HOURS", "").strip()
    override_lookback = int(override_lookback_raw) if override_lookback_raw.isdigit() else 0
    if override_lookback > 0:
        since_unix = max(now_unix - (override_lookback * 3600), MIN_THREADS_SINCE)
    elif state["last_run_unix"] > 0:
        since_unix = max(state["last_run_unix"] - OVERLAP_SECONDS, MIN_THREADS_SINCE)
    else:
        lookback_hours = int(profile.get("initial_lookback_hours", 24))
        since_unix = max(now_unix - (lookback_hours * 3600), MIN_THREADS_SINCE)
    since_unix = min(since_unix, now_unix - 60)

    skip_replies = bool(profile.get("skip_replies", True))
    search_type = profile.get("search_type", "RECENT")
    search_mode = profile.get("search_mode", "KEYWORD")
    limit = int(profile.get("limit_per_query", 50))
    always_terms = profile.get("always_alert_terms", [])
    exclude_terms = profile.get("exclude_terms", [])
    tag_labels = profile.get("tag_labels") if isinstance(profile.get("tag_labels"), dict) else None
    sheets_enabled = bool(profile.get("sheets_enabled", True))
    show_crm_link = bool(profile.get("show_crm_link", sheets_enabled))
    telegram_buttons = str(
        profile.get("telegram_buttons") or ("crm" if sheets_enabled else "claim_only")
    ).strip().lower()
    effective_sheets_webhook_url = sheets_webhook_url if sheets_enabled else ""
    effective_sheets_view_url = sheets_view_url if (sheets_enabled and show_crm_link) else ""
    show_lead_id = bool(show_crm_link and (effective_sheets_webhook_url or effective_sheets_view_url))
    ignore_usernames = {
        str(u).strip().lstrip("@").lower()
        for u in profile.get("ignore_usernames", [])
        if str(u).strip()
    }

    fetched_count = 0
    candidates: dict[str, dict] = {}
    had_fatal_error = False
    had_partial_error = False
    alerts_sent = 0
    sheets_logged = 0
    classified_count = 0
    consecutive_gemini_errors = 0
    sheets_disabled_logged = [False]

    if not effective_sheets_webhook_url:
        if sheets_enabled:
            print(f"[{profile_id}] SHEETS_WEBHOOK_URL not set; Google Sheets CRM logging disabled.")
        sheets_disabled_logged[0] = True

    def ingest_posts(posts: list[dict], default_kw: str = "") -> None:
        nonlocal fetched_count
        for post in posts:
            post_id = str(post.get("id", "")).strip()
            text = str(post.get("text", "")).strip()
            if not post_id or not text:
                continue
            if skip_replies and post.get("is_reply") is True:
                continue
            username = str(post.get("username") or "").strip().lstrip("@").lower()
            if username and username in ignore_usernames:
                continue

            fetched_count += 1
            if post_id in seen_set or post_id in candidates:
                continue
            enriched = dict(post)
            if not enriched.get("_keyword_source"):
                enriched["_keyword_source"] = default_kw
            candidates[post_id] = enriched

    try:
        # 1. Fetch and deduplicate across all queries first (or load sample posts in test/dry mode)
        if test_sample:
            for post in build_sample_posts(now_dt):
                fetched_count += 1
                candidates[str(post["id"])] = post
        elif data_source == "apify":
            apify_cfg = profile.get("apify") if isinstance(profile.get("apify"), dict) else {}
            actor_id = str(apify_cfg.get("actor") or apify_source.DEFAULT_APIFY_ACTOR).strip()
            raw_queries = apify_cfg.get("queries") or profile.get("queries", [])
            q_texts = [
                str(e["q"] if isinstance(e, dict) else e).strip()
                for e in raw_queries
                if str(e["q"] if isinstance(e, dict) else e).strip()
            ]
            apify_limit = int(apify_cfg.get("limit_per_query", min(limit, 10)))
            apify_sort = str(apify_cfg.get("search_sort", "recent"))
            max_charge = float(
                apify_cfg.get("max_total_charge_usd", apify_source.DEFAULT_MAX_CHARGE_USD)
            )
            posts, err = search_threads_apify(
                apify_token,
                q_texts,
                since_unix,
                actor_id=actor_id,
                limit_per_query=apify_limit,
                search_sort=apify_sort,
                max_total_charge_usd=max_charge,
            )
            if err is not None:
                http_status = err.get("http_status")
                err_type = str(err.get("type") or "").lower()
                msg = redact_secrets(str(err.get("message", "Unknown Apify error")), all_secrets)
                print(f"[{profile_id}] Apify error ({actor_id}): {msg}")
                if http_status in {401, 403}:
                    send_runtime_error_alert(
                        tg_token,
                        tg_chat_id,
                        f"{profile_name} — Apify API token invalid",
                        "Verify APIFY_API_TOKEN in GitHub Actions Secrets.",
                        secrets=all_secrets,
                        dry_run=dry_run,
                    )
                    had_fatal_error = True
                elif http_status == 402 or "limit" in err_type or "exceeded" in msg.lower():
                    send_runtime_error_alert(
                        tg_token,
                        tg_chat_id,
                        f"{profile_name} — Apify monthly credit limit reached",
                        "Free $5 monthly credit exhausted; runs will resume after cycle reset.",
                        secrets=all_secrets,
                        dry_run=dry_run,
                    )
                    had_fatal_error = True
                else:
                    had_partial_error = True
            else:
                ingest_posts(posts, default_kw=q_texts[0] if len(q_texts) == 1 else "")
        else:
            for entry in profile.get("queries", []):
                if isinstance(entry, dict):
                    q_text = entry["q"]
                    q_mode = entry.get("search_mode", search_mode)
                else:
                    q_text = str(entry)
                    q_mode = search_mode

                posts, err = search_threads(
                    threads_token, q_text, since_unix, search_type, q_mode, limit
                )
                if err is not None:
                    code = err.get("code")
                    http_status = err.get("http_status")
                    msg = redact_secrets(str(err.get("message", "Unknown Threads API error")), all_secrets)
                    print(f"[{profile_id}] API error on '{q_text}': {msg}")
                    if code == 190 or http_status == 401:
                        send_runtime_error_alert(
                            tg_token,
                            tg_chat_id,
                            f"{profile_name} — Threads token expired or invalid (code 190)",
                            "Refresh your Meta Threads long-lived token and update THREADS_ACCESS_TOKEN.",
                            secrets=all_secrets,
                            dry_run=dry_run,
                        )
                        had_fatal_error = True
                        break
                    if code == 10 or http_status == 403:
                        send_runtime_error_alert(
                            tg_token,
                            tg_chat_id,
                            f"{profile_name} — Threads API permission denied",
                            f"{msg} (verify threads_keyword_search approval).",
                            secrets=all_secrets,
                            dry_run=dry_run,
                        )
                        had_fatal_error = True
                        break
                    had_partial_error = True
                    continue

                ingest_posts(posts, default_kw=q_text)
                time.sleep(0.4)

        # 2. Seed mode: mark current posts as seen without calling Gemini or Telegram
        if not had_fatal_error and seed_only and not test_sample:
            for post_id in candidates:
                seen_set.add(post_id)
                seen_ids.append(post_id)

        # 3. Normal watch / test_sample mode: direct mentions -> pre-filter -> batched Gemini -> Telegram + Sheets
        elif not had_fatal_error and candidates:
            to_classify: list[dict] = []

            for post_id, post in candidates.items():
                text = str(post.get("text", "")).strip()
                matched_term = matches_always_alert(text, always_terms)
                if matched_term:
                    result = {
                        "lead": True,
                        "urgency": "urgent",
                        "category": "Direct Mention",
                        "area": "",
                        "confidence": 1.0,
                        "reason": f"Matched direct keyword: {matched_term}",
                    }
                    alert_html = format_alert(
                        profile_name,
                        result,
                        post,
                        is_test=test_sample,
                        sheets_view_url=effective_sheets_view_url,
                        include_lead_id=show_lead_id,
                        tag_labels=tag_labels,
                    )
                    if dry_run:
                        print(f"[{profile_id}] dry-run Telegram alert ({post_id}):\n{alert_html}")
                        alerts_sent += 1
                    else:
                        lead_id = make_lead_id(post_id, str(post.get("permalink") or ""))
                        if telegram_buttons == "claim_only":
                            markup = build_lead_reply_markup(lead_id, mode="claim_only")
                        elif telegram_buttons == "spam_only" and effective_sheets_webhook_url:
                            markup = build_lead_reply_markup(lead_id, mode="spam_only")
                        elif telegram_buttons == "crm" and effective_sheets_webhook_url:
                            markup = build_lead_reply_markup(lead_id, mode="crm")
                        else:
                            markup = None
                        try:
                            if markup:
                                send_telegram(tg_token, tg_chat_id, alert_html, reply_markup=markup)
                            else:
                                send_telegram(tg_token, tg_chat_id, alert_html)
                            alerts_sent += 1
                            time.sleep(0.3)
                        except Exception as exc:
                            print(
                                f"[{profile_id}] Telegram send failed for {post_id}: "
                                f"{redact_secrets(str(exc), all_secrets)}"
                            )
                            had_partial_error = True
                            continue

                    if effective_sheets_webhook_url and _log_lead_to_sheets(
                        profile_id=profile_id,
                        post=post,
                        result=result,
                        now_dt=now_dt,
                        sheets_webhook_url=effective_sheets_webhook_url,
                        sheets_webhook_secret=sheets_webhook_secret,
                        dry_run=dry_run or test_sample,
                        sheets_disabled_logged=sheets_disabled_logged,
                    ):
                        sheets_logged += 1

                    seen_set.add(post_id)
                    seen_ids.append(post_id)
                    continue

                if matches_excluded_term(text, exclude_terms):
                    seen_set.add(post_id)
                    seen_ids.append(post_id)
                    continue

                to_classify.append(post)

            for i in range(0, len(to_classify), GEMINI_BATCH_SIZE):
                batch = to_classify[i : i + GEMINI_BATCH_SIZE]
                if dry_run and not gemini_api_key:
                    batch_results = {
                        str(p["id"]): {
                            "id": str(p["id"]),
                            "lead": "sample_promo" not in str(p["id"]),
                            "urgency": "urgent" if "urgent" in str(p["id"]) else "later",
                            "category": "Hand Bouquet",
                            "area": "PIK" if "urgent" in str(p["id"]) else "BSD",
                            "confidence": 0.9,
                            "reason": "Dry-run synthetic classification",
                        }
                        for p in batch
                    }
                else:
                    batch_results = classify_batch(
                        gemini_api_key, gemini_model, prompt_template, batch, now_dt
                    )

                if batch_results is None:
                    consecutive_gemini_errors += 1
                    print(
                        f"[{profile_id}] Gemini batch failed ({len(batch)} posts); "
                        "will retry on next run."
                    )
                    had_partial_error = True
                    if consecutive_gemini_errors >= MAX_CONSECUTIVE_GEMINI_ERRORS:
                        send_runtime_error_alert(
                            tg_token,
                            tg_chat_id,
                            f"{profile_name} — repeated Gemini classification failures",
                            "Multiple Gemini batches failed in a single run.",
                            secrets=all_secrets,
                            dry_run=dry_run,
                        )
                        had_fatal_error = True
                        break
                    break
                consecutive_gemini_errors = 0

                for post in batch:
                    post_id = str(post["id"])
                    result = batch_results.get(post_id)
                    if result is None:
                        had_partial_error = True
                        continue

                    classified_count += 1
                    if test_sample or dry_run:
                        print(
                            f"[{profile_id}] sample {post_id}: lead={result.get('lead')} "
                            f"urgency={normalize_urgency_tier(result.get('urgency'))} "
                            f"reason={result.get('reason')}"
                        )
                    if bool(result.get("lead")):
                        alert_html = format_alert(
                            profile_name,
                            result,
                            post,
                            is_test=test_sample,
                            sheets_view_url=effective_sheets_view_url,
                            include_lead_id=show_lead_id,
                            tag_labels=tag_labels,
                        )
                        if dry_run:
                            print(f"[{profile_id}] dry-run Telegram alert ({post_id}):\n{alert_html}")
                            alerts_sent += 1
                        else:
                            lead_id = make_lead_id(post_id, str(post.get("permalink") or ""))
                            if telegram_buttons == "claim_only":
                                markup = build_lead_reply_markup(lead_id, mode="claim_only")
                            elif telegram_buttons == "spam_only" and effective_sheets_webhook_url:
                                markup = build_lead_reply_markup(lead_id, mode="spam_only")
                            elif telegram_buttons == "crm" and effective_sheets_webhook_url:
                                markup = build_lead_reply_markup(lead_id, mode="crm")
                            else:
                                markup = None
                            try:
                                if markup:
                                    send_telegram(
                                        tg_token, tg_chat_id, alert_html, reply_markup=markup
                                    )
                                else:
                                    send_telegram(tg_token, tg_chat_id, alert_html)
                                alerts_sent += 1
                                time.sleep(0.3)
                            except Exception as exc:
                                print(
                                    f"[{profile_id}] Telegram send failed for {post_id}: "
                                    f"{redact_secrets(str(exc), all_secrets)}"
                                )
                                had_partial_error = True
                                continue

                        # Sheets CRM logging runs after Telegram and never blocks alert delivery
                        if effective_sheets_webhook_url and _log_lead_to_sheets(
                            profile_id=profile_id,
                            post=post,
                            result=result,
                            now_dt=now_dt,
                            sheets_webhook_url=effective_sheets_webhook_url,
                            sheets_webhook_secret=sheets_webhook_secret,
                            dry_run=dry_run or test_sample,
                            sheets_disabled_logged=sheets_disabled_logged,
                        ):
                            sheets_logged += 1

                    seen_set.add(post_id)
                    seen_ids.append(post_id)
    finally:
        if not test_sample and not dry_run:
            next_last_run = (
                now_unix
                if (not had_fatal_error and not had_partial_error)
                else state["last_run_unix"]
            )
            save_state(profile_id, next_last_run, seen_ids, state_dir=state_dir)

    mode_label = (
        "dry_run"
        if dry_run
        else ("test_sample" if test_sample else ("seed" if seed_only else "watch"))
    )
    source_label = "sample" if test_sample else data_source
    print(
        f"[{profile_id}] source={source_label} | mode={mode_label} | "
        f"fetched={fetched_count} | unique_new={len(candidates)} | "
        f"classified={classified_count} | alerts_sent={alerts_sent} | "
        f"sheets_logged={sheets_logged}"
    )
    if had_fatal_error or (test_sample and had_partial_error):
        return 1
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Config-driven Threads lead watcher")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run without sending Telegram messages, writing state, or posting to Sheets",
    )
    parser.add_argument(
        "--test-sample",
        action="store_true",
        help="Use 3 synthetic Indonesian florist sample posts instead of calling live search APIs",
    )
    parser.add_argument(
        "--seed-only",
        action="store_true",
        help="Record current post IDs without calling Gemini or sending alerts",
    )
    parser.add_argument(
        "--profile",
        default="",
        help="Optional profile id to run (defaults to ONLY_PROFILE env var or all enabled)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    threads_token = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
    apify_token = os.environ.get("APIFY_API_TOKEN", "").strip()
    gemini_api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gemini_model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
    seed_only = args.seed_only or env_bool("SEED_ONLY", default=False)
    test_sample = args.test_sample or env_bool("TEST_SAMPLE", default=False)
    dry_run = args.dry_run or env_bool("DRY_RUN", default=False)
    only_profile = args.profile.strip() or os.environ.get("ONLY_PROFILE", "").strip()

    sheets_webhook_url = os.environ.get("SHEETS_WEBHOOK_URL", "").strip()
    sheets_webhook_secret = os.environ.get("SHEETS_WEBHOOK_SECRET", "").strip()
    sheets_view_url = os.environ.get("SHEETS_VIEW_URL", "").strip()

    fallback_tg_token = os.environ.get("FLORIST_TELEGRAM_TOKEN", "").strip()
    fallback_tg_chat = os.environ.get("FLORIST_TELEGRAM_CHAT_ID", "").strip()
    all_secrets = (
        threads_token,
        apify_token,
        gemini_api_key,
        fallback_tg_token,
        sheets_webhook_secret,
    )

    profile_files = sorted(PROFILES_DIR.glob("*.json"))
    if not profile_files:
        print("No profiles found in profiles/.")
        return 1

    active_profiles: list[dict] = []
    for path in profile_files:
        profile = json.loads(path.read_text(encoding="utf-8"))
        if only_profile and profile.get("id") != only_profile:
            continue
        if not profile.get("enabled", False):
            print(f"[{profile.get('id', path.stem)}] skipped (enabled=false)")
            continue
        active_profiles.append(profile)

    if not active_profiles:
        print("No enabled profiles matched.")
        return 0

    active_sources = {resolve_data_source(p) for p in active_profiles}
    missing_meta = "meta" in active_sources and not threads_token
    missing_apify = "apify" in active_sources and not apify_token

    if dry_run and (missing_meta or missing_apify) and not test_sample:
        print("[watcher] dry-run without live source token; using synthetic sample posts.")
        test_sample = True

    if not test_sample and missing_meta:
        print("Missing THREADS_ACCESS_TOKEN.", file=sys.stderr)
        send_runtime_error_alert(
            fallback_tg_token,
            fallback_tg_chat,
            "missing configuration",
            "THREADS_ACCESS_TOKEN is not set (required by data_source=meta).",
            secrets=all_secrets,
            dry_run=dry_run,
        )
        return 1
    if not test_sample and missing_apify:
        print("Missing APIFY_API_TOKEN.", file=sys.stderr)
        send_runtime_error_alert(
            fallback_tg_token,
            fallback_tg_chat,
            "missing configuration",
            "APIFY_API_TOKEN is not set (required by data_source=apify).",
            secrets=all_secrets,
            dry_run=dry_run,
        )
        return 1
    if (test_sample or not seed_only) and not gemini_api_key and not dry_run:
        print("Missing GEMINI_API_KEY.", file=sys.stderr)
        send_runtime_error_alert(
            fallback_tg_token,
            fallback_tg_chat,
            "missing configuration",
            "GEMINI_API_KEY is not set.",
            secrets=all_secrets,
            dry_run=dry_run,
        )
        return 1

    exit_code = 0
    try:
        for profile in active_profiles:
            exit_code = max(
                exit_code,
                run_profile(
                    profile,
                    threads_token=threads_token,
                    apify_token=apify_token,
                    gemini_api_key=gemini_api_key,
                    gemini_model=gemini_model,
                    seed_only=seed_only,
                    test_sample=test_sample,
                    dry_run=dry_run,
                    sheets_webhook_url=sheets_webhook_url,
                    sheets_webhook_secret=sheets_webhook_secret,
                    sheets_view_url=sheets_view_url,
                ),
            )
    except Exception as exc:
        safe_err = redact_secrets(str(exc), all_secrets)
        print(f"Unhandled watcher error: {safe_err}", file=sys.stderr)
        send_runtime_error_alert(
            fallback_tg_token,
            fallback_tg_chat,
            f"unhandled {type(exc).__name__}",
            safe_err,
            secrets=all_secrets,
            dry_run=dry_run,
        )
        return 1

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
