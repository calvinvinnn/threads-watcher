"""Pluggable Apify Threads keyword-search adapter (pure Python stdlib).

Defaults to `pro100chok/threads-scraper-usage` ($2/1k posts on Free tier, $0 start fee,
date-filtered keyword search without login/cookies), with defensive field normalization
so swapping to another Threads search Actor via profile config requires zero code edits.
"""

from datetime import datetime, timezone
import json
from urllib.error import URLError

from classifier import http_request, redact_secrets

APIFY_API_BASE = "https://api.apify.com/v2"
DEFAULT_APIFY_ACTOR = "pro100chok/threads-scraper-usage"
DEFAULT_MAX_CHARGE_USD = 0.05
DEFAULT_APIFY_TIMEOUT = 180


def actor_to_slug(actor_id: str) -> str:
    clean = str(actor_id or DEFAULT_APIFY_ACTOR).strip()
    return clean.replace("/", "~")


def format_utc_date(unix_ts: int) -> str:
    return datetime.fromtimestamp(int(unix_ts), tz=timezone.utc).strftime("%Y-%m-%d")


def _extract_timestamp_iso(item: dict) -> tuple[str, int | None]:
    """Return (iso_timestamp_str, unix_seconds_or_none) from common Apify Threads fields."""
    raw_iso = item.get("created_at") or item.get("timestamp") or item.get("published_at")
    raw_unix = item.get("taken_at") or item.get("created_at_unix")

    unix_val: int | None = None
    if raw_unix is not None and raw_unix != "":
        try:
            num = float(raw_unix)
            if num > 10_000_000_000:  # milliseconds -> seconds
                num = num / 1000.0
            unix_val = int(num)
        except (TypeError, ValueError):
            unix_val = None

    if isinstance(raw_iso, str) and raw_iso.strip():
        iso_clean = raw_iso.strip()
        if unix_val is None:
            try:
                parsed = datetime.fromisoformat(iso_clean.replace("Z", "+00:00"))
                unix_val = int(parsed.timestamp())
            except ValueError:
                pass
        return iso_clean, unix_val

    if unix_val is not None:
        iso_str = datetime.fromtimestamp(unix_val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
        return iso_str, unix_val

    return "", None


def normalize_apify_item(item: dict, fallback_query: str = "") -> dict | None:
    """Normalize an Apify dataset row into the same post dict shape as Meta Threads API."""
    if not isinstance(item, dict):
        return None
    if item.get("error"):
        return None

    text = str(item.get("text") or item.get("caption") or item.get("post_text") or "").strip()
    if not text:
        return None

    code = str(item.get("code") or item.get("shortcode") or "").strip()
    post_id = str(
        item.get("id") or item.get("pk") or item.get("post_id") or code or ""
    ).strip()
    if not post_id:
        return None

    user_obj = item.get("user") if isinstance(item.get("user"), dict) else {}
    username = str(
        item.get("username")
        or user_obj.get("username")
        or item.get("author")
        or item.get("author_username")
        or ""
    ).strip().lstrip("@")

    permalink = str(
        item.get("url") or item.get("post_url") or item.get("permalink") or ""
    ).strip()
    if not permalink and username and code:
        permalink = f"https://www.threads.com/@{username}/post/{code}"

    ts_iso, ts_unix = _extract_timestamp_iso(item)
    is_reply = bool(
        item.get("is_reply") is True
        or item.get("reply_to_post_id")
        or item.get("in_reply_to_id")
        or item.get("reply_to_username")
    )
    keyword_source = str(
        item.get("source_target")
        or item.get("query")
        or item.get("search_query")
        or item.get("keyword")
        or fallback_query
    ).strip()

    normalized = {
        "id": post_id,
        "text": text,
        "username": username,
        "permalink": permalink,
        "timestamp": ts_iso,
        "is_reply": is_reply,
        "_keyword_source": keyword_source,
    }
    if ts_unix is not None:
        normalized["_timestamp_unix"] = ts_unix
    return normalized


def build_actor_input(
    actor_id: str,
    queries: list[str],
    since_unix: int,
    *,
    limit_per_query: int = 9,
    search_sort: str = "recent",
) -> dict:
    """Build Actor input JSON tailored to the configured Apify Threads scraper."""
    after_date = format_utc_date(since_unix)
    clean_queries = [str(q).strip() for q in queries if str(q).strip()]
    limit_int = max(1, int(limit_per_query))
    sort_clean = str(search_sort or "recent").strip().lower()
    actor_lower = str(actor_id or DEFAULT_APIFY_ACTOR).strip().lower()

    if "memo23" in actor_lower:
        return {
            "keywords": clean_queries,
            "maxItems": limit_int,
            "searchSortType": sort_clean,
            "postedAfter": datetime.fromtimestamp(int(since_unix), tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "strictKeywordMatch": True,
        }

    # Default: pro100chok/threads-scraper-usage (also compatible with standard search schemas)
    return {
        "action": "search",
        "targets": clean_queries,
        "maxItems": limit_int,
        "serp_type": "default",
        "searchSort": sort_clean,
        "afterDate": after_date,
    }


def search_threads_apify(
    apify_token: str,
    queries: list[str],
    since_unix: int,
    *,
    actor_id: str = DEFAULT_APIFY_ACTOR,
    limit_per_query: int = 9,
    search_sort: str = "recent",
    max_total_charge_usd: float = DEFAULT_MAX_CHARGE_USD,
    timeout: int = DEFAULT_APIFY_TIMEOUT,
    http_fn=None,
) -> tuple[list[dict], dict | None]:
    """Run an Apify Threads Search Actor synchronously for all queries in one run.

    Returns (normalized_posts, error_dict_or_none).
    """
    token = str(apify_token or "").strip()
    if not token:
        return [], {"http_status": 401, "message": "APIFY_API_TOKEN is not set"}

    clean_queries = [str(q).strip() for q in queries if str(q).strip()]
    if not clean_queries:
        return [], None

    slug = actor_to_slug(actor_id)
    url = f"{APIFY_API_BASE}/acts/{slug}/run-sync-get-dataset-items"
    params = {
        "format": "json",
        "clean": "true",
        "timeout": str(max(30, min(int(timeout), 300))),
    }
    if max_total_charge_usd and float(max_total_charge_usd) > 0:
        params["maxTotalChargeUsd"] = f"{float(max_total_charge_usd):.4f}".rstrip("0").rstrip(".")

    payload = build_actor_input(
        actor_id,
        clean_queries,
        since_unix,
        limit_per_query=limit_per_query,
        search_sort=search_sort,
    )
    requester = http_fn or http_request
    try:
        status, body = requester(
            "POST",
            url,
            params=params,
            json_body=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )
    except (URLError, TimeoutError, OSError) as exc:
        return [], {"message": redact_secrets(str(exc), (token,))}

    try:
        parsed = json.loads(body) if body else []
    except ValueError:
        parsed = {}

    if status < 200 or status >= 300:
        err_obj = parsed.get("error") if isinstance(parsed, dict) else None
        msg = ""
        err_type = ""
        if isinstance(err_obj, dict):
            msg = str(err_obj.get("message") or "")
            err_type = str(err_obj.get("type") or "")
        elif isinstance(err_obj, str):
            msg = err_obj
        if not msg:
            msg = f"Apify HTTP {status}: {body[:200]}"
        return [], {
            "http_status": status,
            "type": err_type,
            "message": redact_secrets(msg, (token,)),
        }

    if not isinstance(parsed, list):
        return [], {
            "http_status": status,
            "message": "Unexpected Apify dataset response (expected JSON array)",
        }

    fallback_q = clean_queries[0] if len(clean_queries) == 1 else ""
    # Allow 1-hour buffer before since_unix to handle clock skew / date-only filters
    min_ts = int(since_unix) - 3600
    posts: list[dict] = []
    for raw_item in parsed:
        post = normalize_apify_item(raw_item, fallback_query=fallback_q)
        if post is None:
            continue
        ts_unix = post.get("_timestamp_unix")
        if ts_unix is not None and ts_unix < min_ts:
            continue
        posts.append(post)

    return posts, None
