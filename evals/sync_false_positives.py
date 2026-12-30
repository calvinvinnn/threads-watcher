#!/usr/bin/env python3
"""Harvest False Positive rows from the CRM Google Sheet into evals/golden_posts.json.

Anonymizes PII (@handles, phone/WhatsApp numbers, emails, URLs) and deduplicates
idempotently by content hash and normalized text so re-running never adds duplicates.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from classifier import http_request, redact_secrets  # noqa: E402
from evals import run_eval  # noqa: E402

DEFAULT_DATASET = run_eval.DEFAULT_DATASET

# PII scrubbing patterns (order matters: emails/URLs before @handles & digits)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_WA_LINK_RE = re.compile(r"(?:https?://)?(?:wa\.me|api\.whatsapp\.com|bit\.ly)/\S+", re.IGNORECASE)
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_HANDLE_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@[A-Za-z0-9_.]{2,}")
# Indonesian / international phone numbers (e.g. +62 812-3456-7890, 08123456789, 62812 345 6789)
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?62|0)\s*8\d{1,2}[\s.-]*\d{3,4}[\s.-]*\d{3,5}(?!\d)"
)


def anonymize_text(text: str) -> str:
    """Scrub personally identifiable information before saving to the eval dataset."""
    clean = str(text or "").strip()
    if not clean:
        return ""
    clean = _EMAIL_RE.sub("[EMAIL]", clean)
    clean = _WA_LINK_RE.sub("[PHONE]", clean)
    clean = _URL_RE.sub("[URL]", clean)
    clean = _PHONE_RE.sub("[PHONE]", clean)
    clean = _HANDLE_RE.sub("@user", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def normalize_for_dedup(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def compute_source_hash(anonymized_text: str) -> str:
    norm = normalize_for_dedup(anonymized_text)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def fetch_false_positives(
    webhook_url: str,
    webhook_secret: str,
    *,
    timeout: int = 20,
    http_fn=None,
) -> list[dict]:
    """Query Apps Script Web App for Leads rows marked status='False Positive'."""
    url = str(webhook_url or "").strip()
    secret = str(webhook_secret or "").strip()
    if not url or not secret:
        raise ValueError("SHEETS_WEBHOOK_URL and SHEETS_WEBHOOK_SECRET are required.")

    requester = http_fn or http_request
    status, body = requester(
        "POST",
        url,
        json_body={"type": "export_false_positives", "secret": secret},
        timeout=timeout,
    )
    if status < 200 or status >= 300:
        safe = redact_secrets(body[:200], (secret, url))
        raise RuntimeError(f"Sheets webhook HTTP {status}: {safe}")

    try:
        parsed = json.loads(body) if body else {}
    except ValueError as exc:
        raise RuntimeError("Sheets webhook returned non-JSON response") from exc

    if not parsed.get("ok"):
        err = redact_secrets(str(parsed.get("error") or "unknown error"), (secret, url))
        raise RuntimeError(f"Sheets webhook rejected export: {err}")

    rows = parsed.get("rows", [])
    if not isinstance(rows, list):
        raise RuntimeError("Sheets webhook response missing 'rows' list")
    return rows


def next_fp_number(cases: list[dict]) -> int:
    highest = 0
    for case in cases:
        match = re.match(r"^fp-(\d+)$", str(case.get("id") or "").strip())
        if match:
            highest = max(highest, int(match.group(1)))
    return highest + 1


def merge_false_positives(
    dataset: dict,
    rows: list[dict],
) -> tuple[dict, list[dict], int]:
    """Merge anonymized False Positive rows into a copy of dataset.

    Returns (updated_dataset, added_cases, skipped_count).
    """
    updated = json.loads(json.dumps(dataset))
    cases = updated.setdefault("cases", [])

    existing_hashes: set[str] = set()
    existing_norms: set[str] = set()
    for case in cases:
        if case.get("source_hash"):
            existing_hashes.add(str(case["source_hash"]).strip())
        norm = normalize_for_dedup(case.get("text", ""))
        if norm:
            existing_norms.add(norm)
            existing_hashes.add(compute_source_hash(case.get("text", "")))

    seq = next_fp_number(cases)
    added: list[dict] = []
    skipped = 0

    for row in rows:
        raw_snippet = str(row.get("post_snippet") or row.get("text") or "").strip()
        anon_text = anonymize_text(raw_snippet)
        if len(anon_text) < 8:
            skipped += 1
            continue

        norm = normalize_for_dedup(anon_text)
        src_hash = compute_source_hash(anon_text)
        if src_hash in existing_hashes or norm in existing_norms:
            skipped += 1
            continue

        kw = str(row.get("keyword_source") or "prod_harvest").strip() or "prod_harvest"
        prior_reason = anonymize_text(str(row.get("reason") or "").strip())
        note = "Harvested from CRM False Positive (anonymized)."
        if prior_reason:
            note = f"Harvested from CRM False Positive. Prior model reason: {prior_reason[:120]}"

        new_case = {
            "id": f"fp-{seq:03d}",
            "text": anon_text,
            "keyword_source": kw,
            "expected_is_lead": False,
            "expected_urgency": "NORMAL",
            "expected_area": "",
            "expected_category": "",
            "edge_case_tag": "prod_false_positive",
            "source_hash": src_hash,
            "notes": note,
        }
        cases.append(new_case)
        added.append(new_case)
        existing_hashes.add(src_hash)
        existing_norms.add(norm)
        seq += 1

    if added:
        updated["is_synthetic_starter"] = False

    errors = run_eval.validate_dataset(updated)
    if errors:
        raise ValueError(f"Merged dataset failed schema validation: {errors}")

    return updated, added, skipped


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync anonymized False Positives from Google Sheets into evals/golden_posts.json."
    )
    parser.add_argument(
        "--dataset",
        default=str(DEFAULT_DATASET),
        help="Path to golden_posts.json",
    )
    parser.add_argument(
        "--from-json",
        default="",
        help="Optional local JSON file with exported rows (for offline testing)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview newly harvested cases without modifying the dataset file",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    dataset_path = Path(args.dataset)
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))

    if args.from_json:
        raw = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
        rows = raw.get("rows", raw) if isinstance(raw, dict) else raw
    else:
        webhook_url = os.environ.get("SHEETS_WEBHOOK_URL", "").strip()
        webhook_secret = os.environ.get("SHEETS_WEBHOOK_SECRET", "").strip()
        if not webhook_url or not webhook_secret:
            print("Missing SHEETS_WEBHOOK_URL or SHEETS_WEBHOOK_SECRET; cannot export from Sheet.")
            return 1
        rows = fetch_false_positives(webhook_url, webhook_secret)

    updated, added, skipped = merge_false_positives(dataset, rows)
    print(
        f"Fetched {len(rows)} False Positive row(s): "
        f"{len(added)} new, {skipped} skipped/duplicate."
    )
    for case in added:
        print(f"  + {case['id']} [{case['keyword_source']}]: {case['text'][:90]}")

    if added and not args.dry_run:
        dataset_path.write_text(
            json.dumps(updated, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(f"Updated {dataset_path} (total cases: {len(updated['cases'])}).")
    elif args.dry_run:
        print("Dry-run mode: dataset file left untouched.")
    else:
        print("No new False Positives to add.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
