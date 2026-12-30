from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

WIB_TZ = timezone(timedelta(hours=7))
GEMINI_BATCH_SIZE = 15
MAX_GEMINI_RETRIES = 2

VALID_CATEGORIES = (
    "Hand Bouquet",
    "Wedding / Event",
    "Corporate Floral",
    "Table Arrangement / Hamper",
    "Floral Workshop",
)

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
            "confidence": {"type": "NUMBER"},
            "reason": {"type": "STRING"},
        },
        "required": ["id", "lead", "urgency", "category", "area", "confidence", "reason"],
    },
}

_SECRET_PATTERNS = (
    re.compile(r"([?&](?:key|access_token|secret)=)([^&\s\"']+)", re.IGNORECASE),
    re.compile(r"(/bot)(\d+:[A-Za-z0-9_-]+)"),
    re.compile(r"\b(AQ\.[A-Za-z0-9._-]{10,})\b"),
    re.compile(r"\b(AIza[A-Za-z0-9_-]{15,})\b"),
    re.compile(r"\b(THAA[A-Za-z0-9_-]{10,})\b"),
    re.compile(r"\b((?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{10,})\b"),
    re.compile(r"(Bearer\s+)([A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE),
)


def redact_secrets(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Scrub known secret values and common token patterns from logs and alerts."""
    redacted = str(text or "")
    for secret in secrets:
        clean = str(secret or "").strip()
        if len(clean) >= 4:
            redacted = redacted.replace(clean, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        if pattern.groups == 2:
            redacted = pattern.sub(r"\1[REDACTED]", redacted)
        else:
            redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def http_request(
    method: str,
    url: str,
    *,
    params: dict | None = None,
    json_body: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 25,
) -> tuple[int, str]:
    """Minimal stdlib HTTP client returning (status_code, response_text)."""
    full_url = f"{url}?{urlencode(params)}" if params else url
    req_headers = {"User-Agent": "threads-watcher/1.0"}
    if headers:
        req_headers.update(headers)
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    req = Request(full_url, data=data, headers=req_headers, method=method)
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
        return dt.strftime("%d %b %Y, %H:%M WIB")
    except ValueError:
        return ""


def format_wib_sheet_timestamp(dt: datetime) -> str:
    """Format a datetime as YYYY-MM-DD HH:MM in WIB for Google Sheets CRM logging."""
    return dt.astimezone(WIB_TZ).strftime("%Y-%m-%d %H:%M")


def normalize_urgency_tier(raw: str | None) -> str:
    """Normalize urgency strings to the two CRM/eval tiers: URGENT or NORMAL."""
    clean = str(raw or "").strip().lower()
    if clean == "urgent":
        return "URGENT"
    return "NORMAL"


def make_lead_id(post_id: str, post_url: str = "") -> str:
    """Generate a deterministic lead_id derived from the Threads post ID for idempotent writes."""
    clean_id = str(post_id or "").strip()
    if clean_id:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", clean_id).strip("_")
        if safe:
            return f"th_{safe}" if not safe.startswith("th_") else safe
    fallback_seed = str(post_url or "").strip()
    digest = hashlib.sha256(fallback_seed.encode("utf-8")).hexdigest()[:16]
    return f"th_{digest}"


def build_classification_prompt(
    prompt_template: str,
    posts: list[dict],
    now_wib: datetime,
) -> str:
    """Render the production Gemini classification prompt for a batch of posts."""
    compact_posts = [
        {
            "id": str(post["id"]),
            "username": str(post.get("username") or ""),
            "posted_at_wib": format_wib_timestamp(post.get("timestamp", "")),
            "text": str(post.get("text") or "").strip()[:900],
        }
        for post in posts
    ]
    now_label = now_wib.astimezone(WIB_TZ).strftime("%A, %Y-%m-%d %H:%M WIB")
    return prompt_template.replace("{{NOW_WIB}}", now_label).replace(
        "{{POSTS_JSON}}", json.dumps(compact_posts, ensure_ascii=False, indent=2)
    )


def classify_batch_with_meta(
    api_key: str,
    model: str,
    prompt_template: str,
    posts: list[dict],
    now_wib: datetime,
    *,
    http_fn=None,
) -> tuple[dict[str, dict] | None, dict]:
    """Classify a batch of posts with Gemini and return (results_map, usage_and_latency_meta)."""
    requester = http_fn or http_request
    prompt = build_classification_prompt(prompt_template, posts, now_wib)
    url = f"{GEMINI_API_BASE}/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
            "responseSchema": GEMINI_RESPONSE_SCHEMA,
        },
    }
    meta = {
        "latency_ms": 0.0,
        "prompt_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "attempts": 0,
        "error": "",
    }

    for attempt in range(MAX_GEMINI_RETRIES + 1):
        meta["attempts"] = attempt + 1
        t0 = time.perf_counter()
        try:
            status, text = requester(
                "POST",
                url,
                params={"key": api_key},
                json_body=payload,
                timeout=35,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            meta["latency_ms"] = round(elapsed_ms, 2)

            if status == 429 or status >= 500:
                safe_text = redact_secrets(text[:200], (api_key,))
                meta["error"] = f"HTTP {status}: {safe_text}"
                print(
                    f"Gemini transient HTTP {status} "
                    f"(attempt {attempt + 1}/{MAX_GEMINI_RETRIES + 1}): {safe_text}"
                )
                if attempt < MAX_GEMINI_RETRIES:
                    time.sleep(2 * (attempt + 1))
                    continue
                return None, meta
            if status < 200 or status >= 300:
                safe_text = redact_secrets(text[:200], (api_key,))
                raise RuntimeError(f"Gemini HTTP {status}: {safe_text}")

            data = json.loads(text)
            usage = data.get("usageMetadata") or {}
            meta["prompt_tokens"] = int(usage.get("promptTokenCount") or 0)
            meta["output_tokens"] = int(usage.get("candidatesTokenCount") or 0)
            meta["total_tokens"] = int(
                usage.get("totalTokenCount")
                or (meta["prompt_tokens"] + meta["output_tokens"])
            )

            raw = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE | re.DOTALL)
            parsed = json.loads(raw)
            if not isinstance(parsed, list):
                meta["error"] = "Gemini response was not a JSON list"
                return None, meta

            results: dict[str, dict] = {}
            for item in parsed:
                if isinstance(item, dict) and item.get("id") and "lead" in item:
                    results[str(item["id"])] = item
            meta["error"] = ""
            return results, meta
        except Exception as exc:
            meta["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            safe_exc = redact_secrets(str(exc), (api_key,))
            meta["error"] = safe_exc
            print(f"Gemini error (attempt {attempt + 1}/{MAX_GEMINI_RETRIES + 1}): {safe_exc}")
            if attempt < MAX_GEMINI_RETRIES:
                time.sleep(2 * (attempt + 1))
                continue
            return None, meta
    return None, meta


def classify_batch(
    api_key: str,
    model: str,
    prompt_template: str,
    posts: list[dict],
    now_wib: datetime,
    *,
    http_fn=None,
) -> dict[str, dict] | None:
    """Backwards-compatible wrapper returning only the classification results dict."""
    results, _ = classify_batch_with_meta(
        api_key,
        model,
        prompt_template,
        posts,
        now_wib,
        http_fn=http_fn,
    )
    return results
