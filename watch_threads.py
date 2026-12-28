from datetime import datetime, timedelta, timezone
import html
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

THREADS_SEARCH_URL = "https://graph.threads.com/v1.0/keyword_search"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
TELEGRAM_API_BASE = "https://api.telegram.org"

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
PROFILES_DIR = Path("profiles")
STATE_DIR = Path("state")

WIB_TZ = timezone(timedelta(hours=7))
MIN_THREADS_SINCE = 1688540400  # Meta's documented floor (July 5, 2023 UTC)
OVERLAP_SECONDS = 1800          # 30-min overlap to catch slightly delayed indexing
MAX_SEEN_IDS = 1500
GEMINI_BATCH_SIZE = 15
MAX_GEMINI_RETRIES = 2

URGENCY_BADGES = {
    "urgent": "🔴 URGENT",
    "later": "🔵 LATER",
}

GEMINI_RESPONSE_SCHEMA = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "id": {"type": "STRING"},
            "lead": {"type": "BOOLEAN"},
            "urgency": {"type": "STRING", "enum": ["urgent", "later"]},
            "category": {"type": "STRING"},
            "area": {"type": "STRING"},
            "reason": {"type": "STRING"},
        },
        "required": ["id", "lead", "urgency", "category", "area", "reason"],
    },
}


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def http_request(
    method: str,
    url: str,
    *,
    params: dict | None = None,
    json_body: dict | None = None,
    timeout: int = 25,
) -> tuple[int, str]:
    """Minimal stdlib HTTP client returning (status_code, response_text)."""
    full_url = f"{url}?{urlencode(params)}" if params else url
    headers = {"User-Agent": "threads-watcher/1.0"}
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = Request(full_url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return exc.code, body


def format_wib_timestamp(iso_ts: str) -> str:
    """Convert Meta's ISO-8601 timestamp into a concise WIB display string."""
    raw = str(iso_ts or "").strip()
    if not raw:
        return ""
    try:
        normalized = raw.replace("Z", "+00:00")
        if re.search(r"[+-]\d{4}$", normalized):
            normalized = normalized[:-2] + ":" + normalized[-2:]
        dt = datetime.fromisoformat(normalized).astimezone(WIB_TZ)
        return dt.strftime("%d %b %H:%M WIB")
    except ValueError:
        return ""


def send_telegram(token: str, chat_id: str, html_message: str) -> None:
    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    status, body = http_request(
        "POST",
        url,
        json_body={
            "chat_id": chat_id,
            "text": html_message,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
        timeout=20,
    )
    if status < 200 or status >= 300:
        raise RuntimeError(f"Telegram HTTP {status}: {body[:200]}")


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
        return [], {"message": str(exc)}
    try:
        body = json.loads(text) if text else {}
    except ValueError:
        body = {}
    if status != 200 or "error" in body:
        return [], body.get("error") or {
            "message": f"HTTP {status}",
            "body": text[:300],
        }
    return body.get("data", []), None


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
    """Classify a batch of posts with Gemini using structured JSON output."""
    compact_posts = [
        {
            "id": str(post["id"]),
            "username": str(post.get("username") or ""),
            "posted_at_wib": format_wib_timestamp(post.get("timestamp", "")),
            "text": str(post.get("text") or "").strip()[:900],
        }
        for post in posts
    ]
    now_label = now_wib.strftime("%A, %Y-%m-%d %H:%M WIB")
    prompt = (
        prompt_template.replace("{{NOW_WIB}}", now_label)
        .replace("{{POSTS_JSON}}", json.dumps(compact_posts, ensure_ascii=False, indent=2))
    )
    url = f"{GEMINI_API_BASE}/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
            "responseSchema": GEMINI_RESPONSE_SCHEMA,
        },
    }

    for attempt in range(MAX_GEMINI_RETRIES + 1):
        try:
            status, text = http_request(
                "POST",
                url,
                params={"key": api_key},
                json_body=payload,
                timeout=35,
            )
            if status == 429 or status >= 500:
                print(
                    f"Gemini transient HTTP {status} "
                    f"(attempt {attempt + 1}/{MAX_GEMINI_RETRIES + 1}): {text[:200]}"
                )
                if attempt < MAX_GEMINI_RETRIES:
                    time.sleep(2 * (attempt + 1))
                    continue
                return None
            if status < 200 or status >= 300:
                raise RuntimeError(f"Gemini HTTP {status}: {text[:200]}")

            data = json.loads(text)
            raw = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE | re.DOTALL)
            parsed = json.loads(raw)
            if not isinstance(parsed, list):
                return None

            results: dict[str, dict] = {}
            for item in parsed:
                if isinstance(item, dict) and item.get("id") and "lead" in item:
                    results[str(item["id"])] = item
            return results
        except Exception as exc:
            print(f"Gemini error (attempt {attempt + 1}/{MAX_GEMINI_RETRIES + 1}): {exc}")
            if attempt < MAX_GEMINI_RETRIES:
                time.sleep(2 * (attempt + 1))
                continue
            return None
    return None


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
) -> str:
    urgency_raw = str(result.get("urgency") or "later").strip().lower()
    urgency_key = "urgent" if urgency_raw == "urgent" else "later"
    badge = URGENCY_BADGES[urgency_key]
    if is_test:
        badge = f"🧪 [TEST] {badge}"

    category = html.escape(str(result.get("category") or profile_name).strip())
    area = html.escape(str(result.get("area") or "").strip())
    reason = html.escape(str(result.get("reason") or "Matched rule").strip())
    username = html.escape(str(post.get("username") or "").strip())
    posted_wib = html.escape(format_wib_timestamp(post.get("timestamp", "")))
    text_clean = re.sub(r"\n{3,}", "\n\n", str(post.get("text") or "").strip())[:500]
    permalink_raw = str(post.get("permalink") or "").strip()

    meta_parts = [f"<b>{category}</b>"]
    if area:
        meta_parts.append(area)
    if username:
        meta_parts.append(f"@{username}")
    if posted_wib:
        meta_parts.append(posted_wib)

    parts = [
        f"<b>{badge}</b>",
        " · ".join(meta_parts),
        f"<i>{reason}</i>",
        "",
        html.escape(text_clean),
    ]
    if permalink_raw:
        permalink = html.escape(permalink_raw, quote=True)
        parts.extend(["", f'<a href="{permalink}">Open Threads post →</a>'])
    return "\n".join(parts)


def run_profile(
    profile: dict,
    threads_token: str,
    gemini_api_key: str,
    gemini_model: str,
    seed_only: bool = False,
    test_sample: bool = False,
    state_dir: Path = STATE_DIR,
) -> int:
    profile_id = profile["id"]
    profile_name = profile.get("name", profile_id)
    tg_token = os.environ.get(profile["telegram_token_env"], "").strip()
    tg_chat_id = os.environ.get(profile["telegram_chat_id_env"], "").strip()
    if not tg_token or not tg_chat_id:
        print(
            f"[{profile_id}] Missing Telegram secrets "
            f"({profile['telegram_token_env']} / {profile['telegram_chat_id_env']})."
        )
        return 1

    prompt_template = Path(profile["prompt_file"]).read_text(encoding="utf-8")
    state = load_state(profile_id, state_dir=state_dir) if not test_sample else {
        "last_run_unix": 0,
        "seen_ids": [],
    }
    seen_ids = state["seen_ids"]
    seen_set = set(seen_ids)

    now_dt = datetime.now(WIB_TZ)
    now_unix = int(now_dt.timestamp())
    if state["last_run_unix"] > 0:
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
    classified_count = 0

    try:
        # 1. Fetch and deduplicate across all queries first (or load sample posts in test mode)
        if test_sample:
            for post in build_sample_posts(now_dt):
                fetched_count += 1
                candidates[str(post["id"])] = post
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
                    msg = err.get("message", "Unknown Threads API error")
                    print(f"[{profile_id}] API error on '{q_text}': {err}")
                    if code == 190:
                        send_telegram(
                            tg_token,
                            tg_chat_id,
                            f"⚠️ <b>{html.escape(profile_name)} paused:</b> Threads access token expired or invalid (code 190). Check the refresh workflow.",
                        )
                        had_fatal_error = True
                        break
                    if code == 10:
                        send_telegram(
                            tg_token,
                            tg_chat_id,
                            f"⚠️ <b>{html.escape(profile_name)} error:</b> Permission denied ({html.escape(str(msg))}). Verify threads_keyword_search approval.",
                        )
                        had_fatal_error = True
                        break
                    had_partial_error = True
                    continue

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
                    candidates[post_id] = post

                time.sleep(0.4)

        # 2. Seed mode: mark current posts as seen without calling Gemini or Telegram
        if not had_fatal_error and seed_only and not test_sample:
            for post_id in candidates:
                seen_set.add(post_id)
                seen_ids.append(post_id)

        # 3. Normal watch / test_sample mode: direct mentions -> pre-filter -> batched Gemini -> Telegram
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
                        "reason": f"Matched direct keyword: {matched_term}",
                    }
                    try:
                        send_telegram(
                            tg_token,
                            tg_chat_id,
                            format_alert(profile_name, result, post, is_test=test_sample),
                        )
                        alerts_sent += 1
                        seen_set.add(post_id)
                        seen_ids.append(post_id)
                        time.sleep(0.3)
                    except Exception as exc:
                        print(f"[{profile_id}] Telegram send failed for {post_id}: {exc}")
                        had_partial_error = True
                    continue

                if matches_excluded_term(text, exclude_terms):
                    seen_set.add(post_id)
                    seen_ids.append(post_id)
                    continue

                to_classify.append(post)

            for i in range(0, len(to_classify), GEMINI_BATCH_SIZE):
                batch = to_classify[i : i + GEMINI_BATCH_SIZE]
                batch_results = classify_batch(
                    gemini_api_key, gemini_model, prompt_template, batch, now_dt
                )
                if batch_results is None:
                    print(
                        f"[{profile_id}] Gemini batch failed ({len(batch)} posts); "
                        "will retry on next run."
                    )
                    had_partial_error = True
                    break

                for post in batch:
                    post_id = str(post["id"])
                    result = batch_results.get(post_id)
                    if result is None:
                        had_partial_error = True
                        continue

                    classified_count += 1
                    if test_sample:
                        print(
                            f"[{profile_id}] sample {post_id}: lead={result.get('lead')} "
                            f"urgency={result.get('urgency')} reason={result.get('reason')}"
                        )
                    if bool(result.get("lead")):
                        try:
                            send_telegram(
                                tg_token,
                                tg_chat_id,
                                format_alert(profile_name, result, post, is_test=test_sample),
                            )
                            alerts_sent += 1
                            time.sleep(0.3)
                        except Exception as exc:
                            print(f"[{profile_id}] Telegram send failed for {post_id}: {exc}")
                            had_partial_error = True
                            continue

                    seen_set.add(post_id)
                    seen_ids.append(post_id)
    finally:
        if not test_sample:
            next_last_run = (
                now_unix
                if (not had_fatal_error and not had_partial_error)
                else state["last_run_unix"]
            )
            save_state(profile_id, next_last_run, seen_ids, state_dir=state_dir)

    mode_label = "test_sample" if test_sample else ("seed" if seed_only else "watch")
    print(
        f"[{profile_id}] mode={mode_label} | "
        f"fetched={fetched_count} | unique_new={len(candidates)} | "
        f"classified={classified_count} | alerts_sent={alerts_sent}"
    )
    if had_fatal_error or (test_sample and had_partial_error):
        return 1
    return 0


def main() -> int:
    threads_token = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
    gemini_api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gemini_model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
    seed_only = env_bool("SEED_ONLY", default=False)
    test_sample = env_bool("TEST_SAMPLE", default=False)
    only_profile = os.environ.get("ONLY_PROFILE", "").strip()

    if not test_sample and not threads_token:
        print("Missing THREADS_ACCESS_TOKEN.", file=sys.stderr)
        return 1
    if (test_sample or not seed_only) and not gemini_api_key:
        print("Missing GEMINI_API_KEY.", file=sys.stderr)
        return 1

    profile_files = sorted(PROFILES_DIR.glob("*.json"))
    if not profile_files:
        print("No profiles found in profiles/.")
        return 1

    exit_code = 0
    ran_any = False

    for path in profile_files:
        profile = json.loads(path.read_text(encoding="utf-8"))
        if only_profile and profile.get("id") != only_profile:
            continue
        if not profile.get("enabled", False):
            print(f"[{profile.get('id', path.stem)}] skipped (enabled=false)")
            continue
        ran_any = True
        exit_code = max(
            exit_code,
            run_profile(
                profile,
                threads_token=threads_token,
                gemini_api_key=gemini_api_key,
                gemini_model=gemini_model,
                seed_only=seed_only,
                test_sample=test_sample,
            ),
        )

    if not ran_any:
        print("No enabled profiles matched.")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
