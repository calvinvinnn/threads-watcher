#!/usr/bin/env python3
"""Automated AI intent evaluation harness reusing the production Gemini classifier."""

import argparse
from datetime import datetime
import json
import math
import os
from pathlib import Path
import sys
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from classifier import (  # noqa: E402
    DEFAULT_GEMINI_MODEL,
    VALID_CATEGORIES,
    WIB_TZ,
    classify_batch_with_meta,
    normalize_urgency_tier,
)

DEFAULT_DATASET = REPO_ROOT / "evals" / "golden_posts.json"
DEFAULT_PROMPT = REPO_ROOT / "prompts" / "florist.txt"
DEFAULT_BASELINE = REPO_ROOT / "evals" / "baseline.json"
DEFAULT_REPORT_MD = REPO_ROOT / "evals" / "latest_report.md"
DEFAULT_REPORT_JSON = REPO_ROOT / "evals" / "latest_report.json"

REQUIRED_CASE_FIELDS = (
    "id",
    "text",
    "keyword_source",
    "expected_is_lead",
    "expected_urgency",
    "expected_area",
    "expected_category",
    "edge_case_tag",
    "notes",
)

AREA_SYNONYMS = {
    "jakarta barat": ("jakbar", "jakarta barat", "citra", "puri", "grogol", "kebon jeruk"),
    "jakarta utara": ("jakut", "jakarta utara", "pik", "pluit", "kelapa gading"),
    "pik": ("pik", "pantai indah kapuk", "jakut", "jakarta utara"),
    "jakarta selatan": ("jaksel", "jakarta selatan", "scbd", "kemang", "senopati", "bintaro"),
    "jakarta pusat": ("jakpus", "jakarta pusat", "menteng", "thamrin", "sudirman"),
    "jakarta timur": ("jaktim", "jakarta timur"),
    "bsd": ("bsd", "tangsel", "tangerang selatan", "serpong"),
    "gading serpong": ("gading serpong", "serpong", "tangsel", "tangerang"),
    "alam sutera": ("alam sutera", "alsut", "tangerang", "tangsel"),
    "karawaci": ("karawaci", "tangerang"),
    "bintaro": ("bintaro", "tangsel", "tangerang selatan", "jaksel"),
    "tangerang": ("tangerang", "tangerang kota", "karawaci"),
    "jakarta / tangerang": ("jakarta", "tangerang", "tangsel", "unspecified"),
}


def validate_dataset(dataset: dict) -> list[str]:
    """Validate golden_posts.json schema and return a list of errors (empty if valid)."""
    errors: list[str] = []
    if not isinstance(dataset, dict):
        return ["Dataset root must be a JSON object"]
    cases = dataset.get("cases")
    if not isinstance(cases, list) or not cases:
        return ["Dataset must contain a non-empty 'cases' list"]

    seen_ids: set[str] = set()
    for idx, case in enumerate(cases):
        if not isinstance(case, dict):
            errors.append(f"Case #{idx} is not an object")
            continue
        for field in REQUIRED_CASE_FIELDS:
            if field not in case:
                errors.append(f"Case #{idx} ({case.get('id', '?')}) missing field '{field}'")
        cid = str(case.get("id") or "").strip()
        if not cid:
            errors.append(f"Case #{idx} has empty id")
        elif cid in seen_ids:
            errors.append(f"Duplicate case id '{cid}'")
        seen_ids.add(cid)

        if not isinstance(case.get("expected_is_lead"), bool):
            errors.append(f"Case '{cid}' expected_is_lead must be boolean")
        if case.get("expected_urgency") not in {"URGENT", "NORMAL"}:
            errors.append(f"Case '{cid}' expected_urgency must be 'URGENT' or 'NORMAL'")

        cat = str(case.get("expected_category") or "")
        if case.get("expected_is_lead") and cat not in VALID_CATEGORIES:
            errors.append(
                f"Case '{cid}' expected_category '{cat}' not in {VALID_CATEGORIES}"
            )
    return errors


def _area_matches(expected_area: str, predicted_area: str) -> bool:
    exp = str(expected_area or "").strip().lower()
    pred = str(predicted_area or "").strip().lower()
    if not exp:
        return True
    if not pred:
        return False
    # Split compound expectations like "BSD / Gading Serpong" or "Alam Sutera / Karawaci"
    parts = [p.strip() for p in exp.split("/") if p.strip()]
    for part in parts:
        tokens = AREA_SYNONYMS.get(part, (part,))
        if any(tok in pred for tok in tokens):
            return True
    return exp in pred or pred in exp


def _category_matches(expected_cat: str, predicted_cat: str) -> bool:
    exp = str(expected_cat or "").strip().lower()
    pred = str(predicted_cat or "").strip().lower()
    if not exp:
        return True
    if not pred:
        return False
    if exp == pred or exp in pred or pred in exp:
        return True
    # Match key noun (bouquet, wedding, corporate, workshop, table/hamper)
    for keyword in ("bouquet", "wedding", "event", "corporate", "workshop", "table", "hamper"):
        if keyword in exp and keyword in pred:
            return True
    return False


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[k], 2)


def _safe_div(num: float, den: float) -> float:
    return round(num / den, 4) if den else 0.0


def estimate_cost_per_1k(
    avg_input_tokens: float,
    avg_output_tokens: float,
    input_usd_per_1m: float | None,
    output_usd_per_1m: float | None,
) -> float | None:
    """Compute estimated USD per 1,000 posts from actual token usage and env-supplied pricing."""
    if input_usd_per_1m is None or output_usd_per_1m is None:
        return None
    if avg_input_tokens <= 0 and avg_output_tokens <= 0:
        return None
    in_cost = (avg_input_tokens * 1000.0 / 1_000_000.0) * input_usd_per_1m
    out_cost = (avg_output_tokens * 1000.0 / 1_000_000.0) * output_usd_per_1m
    return round(in_cost + out_cost, 4)


def score_predictions(
    cases: list[dict],
    predictions: dict[str, dict],
    latencies_ms: list[float] | None = None,
    *,
    prompt_tokens: int = 0,
    output_tokens: int = 0,
    input_usd_per_1m: float | None = None,
    output_usd_per_1m: float | None = None,
) -> dict:
    """Score predictions against golden cases and return structured metrics + per-case results."""
    tp = fp = tn = fn = 0
    urgency_correct = 0
    urgency_total = 0
    expected_urgent_total = 0
    urgent_detected_correctly = 0
    missed_urgent_ids: list[str] = []
    area_correct = 0
    category_correct = 0
    per_case: dict[str, dict] = {}

    for case in cases:
        cid = str(case["id"])
        exp_lead = bool(case["expected_is_lead"])
        exp_urg = normalize_urgency_tier(case["expected_urgency"])
        exp_area = str(case.get("expected_area") or "")
        exp_cat = str(case.get("expected_category") or "")

        pred = predictions.get(cid)
        if pred is None:
            pred_lead = False
            pred_urg = "NORMAL"
            pred_area = ""
            pred_cat = ""
            pred_reason = "missing prediction"
            missing = True
        else:
            pred_lead = bool(pred.get("lead"))
            pred_urg = normalize_urgency_tier(pred.get("urgency"))
            pred_area = str(pred.get("area") or "")
            pred_cat = str(pred.get("category") or "")
            pred_reason = str(pred.get("reason") or "")
            missing = False

        if exp_lead and pred_lead:
            tp += 1
        elif not exp_lead and pred_lead:
            fp += 1
        elif not exp_lead and not pred_lead:
            tn += 1
        else:
            fn += 1

        if exp_lead and exp_urg == "URGENT":
            expected_urgent_total += 1
            if pred_lead and pred_urg == "URGENT":
                urgent_detected_correctly += 1
            else:
                missed_urgent_ids.append(cid)

        urg_match: bool | None = None
        area_match: bool | None = None
        cat_match: bool | None = None

        if exp_lead and pred_lead:
            urgency_total += 1
            urg_match = pred_urg == exp_urg
            if urg_match:
                urgency_correct += 1
            area_match = _area_matches(exp_area, pred_area)
            if area_match:
                area_correct += 1
            cat_match = _category_matches(exp_cat, pred_cat)
            if cat_match:
                category_correct += 1

        # Case passes if lead detection matches AND (for positive leads) urgency matches
        passed = (not missing) and (pred_lead == exp_lead) and (
            (not exp_lead) or (pred_urg == exp_urg)
        )
        per_case[cid] = {
            "passed": passed,
            "edge_case_tag": case.get("edge_case_tag", ""),
            "expected_is_lead": exp_lead,
            "predicted_is_lead": pred_lead,
            "expected_urgency": exp_urg,
            "predicted_urgency": pred_urg,
            "expected_area": exp_area,
            "predicted_area": pred_area,
            "area_match": area_match,
            "expected_category": exp_cat,
            "predicted_category": pred_cat,
            "category_match": cat_match,
            "reason": pred_reason,
        }

    total = len(cases)
    accuracy = _safe_div(tp + tn, total)
    precision = _safe_div(tp, tp + fp)
    recall = _safe_div(tp, tp + fn)
    f1 = _safe_div(2 * precision * recall, precision + recall)
    urgency_accuracy = _safe_div(urgency_correct, urgency_total)
    urgent_recall = (
        _safe_div(urgent_detected_correctly, expected_urgent_total)
        if expected_urgent_total > 0
        else 1.0
    )
    area_match_rate = _safe_div(area_correct, tp)
    category_match_rate = _safe_div(category_correct, tp)

    lat_list = [float(x) for x in (latencies_ms or [])]
    avg_latency_ms = round(sum(lat_list) / len(lat_list), 2) if lat_list else 0.0
    p95_latency_ms = percentile(lat_list, 95)

    avg_in_tokens = round(prompt_tokens / total, 1) if total else 0.0
    avg_out_tokens = round(output_tokens / total, 1) if total else 0.0
    cost_per_1k = estimate_cost_per_1k(
        avg_in_tokens, avg_out_tokens, input_usd_per_1m, output_usd_per_1m
    )

    return {
        "total_cases": total,
        "lead_detection": {
            "accuracy": accuracy,
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "tp": tp,
            "fp": fp,
            "tn": tn,
            "fn": fn,
        },
        "urgency": {
            "tp_urgency_accuracy": urgency_accuracy,
            "tp_urgency_correct": urgency_correct,
            "tp_urgency_total": urgency_total,
            "urgent_recall": urgent_recall,
            "urgent_detected": urgent_detected_correctly,
            "urgent_expected": expected_urgent_total,
            "missed_urgent_ids": missed_urgent_ids,
        },
        "secondary": {
            "area_match_rate": area_match_rate,
            "category_match_rate": category_match_rate,
        },
        "performance": {
            "avg_latency_ms_per_post": avg_latency_ms,
            "p95_latency_ms_per_post": p95_latency_ms,
            "total_prompt_tokens": prompt_tokens,
            "total_output_tokens": output_tokens,
            "avg_prompt_tokens_per_post": avg_in_tokens,
            "avg_output_tokens_per_post": avg_out_tokens,
            "estimated_usd_per_1k_posts": cost_per_1k,
        },
        "per_case": per_case,
    }


def compute_regressions(current_per_case: dict[str, dict], baseline: dict | None) -> dict:
    """Compare per-case pass/fail against a saved baseline."""
    if not baseline or not isinstance(baseline.get("per_case"), dict):
        return {"has_baseline": False, "pass_to_fail": [], "fail_to_pass": []}

    base_cases = baseline["per_case"]
    pass_to_fail: list[dict] = []
    fail_to_pass: list[dict] = []

    for cid, cur in current_per_case.items():
        if cid not in base_cases:
            continue
        prev_passed = bool(base_cases[cid].get("passed"))
        cur_passed = bool(cur.get("passed"))
        if prev_passed and not cur_passed:
            pass_to_fail.append(
                {
                    "id": cid,
                    "edge_case_tag": cur.get("edge_case_tag", ""),
                    "expected": f"lead={cur['expected_is_lead']}, {cur['expected_urgency']}",
                    "predicted": f"lead={cur['predicted_is_lead']}, {cur['predicted_urgency']}",
                }
            )
        elif not prev_passed and cur_passed:
            fail_to_pass.append(
                {
                    "id": cid,
                    "edge_case_tag": cur.get("edge_case_tag", ""),
                }
            )
    return {
        "has_baseline": True,
        "pass_to_fail": pass_to_fail,
        "fail_to_pass": fail_to_pass,
    }


def render_markdown_report(
    report: dict,
    *,
    model: str,
    mode: str,
    min_urgent_recall: float,
) -> str:
    ld = report["lead_detection"]
    urg = report["urgency"]
    sec = report["secondary"]
    perf = report["performance"]
    reg = report["regressions"]

    pct = lambda v: f"{v * 100:.1f}%"
    cost_str = (
        f"${perf['estimated_usd_per_1k_posts']:.4f}"
        if perf["estimated_usd_per_1k_posts"] is not None
        else "N/A (set `GEMINI_INPUT_USD_PER_1M` & `GEMINI_OUTPUT_USD_PER_1M`)"
    )
    gate_passed = urg["urgent_recall"] >= min_urgent_recall
    gate_badge = "PASS" if gate_passed else "FAIL"

    lines = [
        f"# Threads Watcher Eval Report ({mode})",
        "",
        f"- **Model:** `{model}`",
        f"- **Cases Evaluated:** `{report['total_cases']}`",
        f"- **Urgent Recall Gate (`>= {pct(min_urgent_recall)}`):** **{gate_badge}** (`{pct(urg['urgent_recall'])}`)",
        "",
        "## Lead Detection Metrics",
        "| Metric | Value |",
        "|---|---|",
        f"| Accuracy | {pct(ld['accuracy'])} |",
        f"| Precision | {pct(ld['precision'])} |",
        f"| Recall | {pct(ld['recall'])} |",
        f"| F1 Score | {pct(ld['f1'])} |",
        f"| Confusion Matrix | TP={ld['tp']} · FP={ld['fp']} · TN={ld['tn']} · FN={ld['fn']} |",
        "",
        "## Urgency & Secondary Metrics",
        "| Metric | Value |",
        "|---|---|",
        f"| Urgency Accuracy (among TPs) | {pct(urg['tp_urgency_accuracy'])} ({urg['tp_urgency_correct']}/{urg['tp_urgency_total']}) |",
        f"| URGENT Recall (all expected URGENT) | {pct(urg['urgent_recall'])} ({urg['urgent_detected']}/{urg['urgent_expected']}) |",
        f"| Area Match Rate (among TPs) | {pct(sec['area_match_rate'])} |",
        f"| Category Match Rate (among TPs) | {pct(sec['category_match_rate'])} |",
        "",
        "## Latency & Token / Cost Estimate",
        "| Metric | Value |",
        "|---|---|",
        f"| Avg Latency / Post | {perf['avg_latency_ms_per_post']:.1f} ms |",
        f"| p95 Latency / Post | {perf['p95_latency_ms_per_post']:.1f} ms |",
        f"| Avg Tokens / Post | in={perf['avg_prompt_tokens_per_post']} · out={perf['avg_output_tokens_per_post']} |",
        f"| Est. Cost / 1,000 Posts | {cost_str} |",
    ]

    if urg["missed_urgent_ids"]:
        lines.extend(
            [
                "",
                "## Missed URGENT Cases",
                ", ".join(f"`{cid}`" for cid in urg["missed_urgent_ids"]),
            ]
        )

    failures = [
        (cid, row) for cid, row in report["per_case"].items() if not row["passed"]
    ]
    if failures:
        lines.extend(
            [
                "",
                "## Failed Cases",
                "| Case ID | Tag | Expected | Predicted | Reason |",
                "|---|---|---|---|---|",
            ]
        )
        for cid, row in failures:
            exp_str = f"lead={row['expected_is_lead']} ({row['expected_urgency']})"
            pred_str = f"lead={row['predicted_is_lead']} ({row['predicted_urgency']})"
            reason_clean = str(row["reason"]).replace("|", "/")[:100]
            lines.append(
                f"| `{cid}` | `{row['edge_case_tag']}` | {exp_str} | {pred_str} | {reason_clean} |"
            )

    lines.extend(["", "## Regressions vs. Baseline"])
    if not reg["has_baseline"]:
        lines.append("_No baseline file found. Run with `--save-baseline` to record one._")
    else:
        lines.append(
            f"- **PASS → FAIL regressions:** {len(reg['pass_to_fail'])}"
        )
        lines.append(
            f"- **FAIL → PASS improvements:** {len(reg['fail_to_pass'])}"
        )
        if reg["pass_to_fail"]:
            lines.extend(
                [
                    "",
                    "| Case ID | Tag | Expected | Predicted |",
                    "|---|---|---|---|",
                ]
            )
            for item in reg["pass_to_fail"]:
                lines.append(
                    f"| `{item['id']}` | `{item['edge_case_tag']}` | {item['expected']} | {item['predicted']} |"
                )
        if reg["fail_to_pass"]:
            lines.append("")
            lines.append(
                "Improved: " + ", ".join(f"`{item['id']}`" for item in reg["fail_to_pass"])
            )

    return "\n".join(lines) + "\n"


def _parse_optional_float(env_name: str) -> float | None:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _run_mock_predictions(cases: list[dict]) -> tuple[dict[str, dict], list[float], int, int]:
    """Deterministic offline mock predictions for schema and scoring self-verification."""
    preds: dict[str, dict] = {}
    latencies: list[float] = []
    for case in cases:
        cid = str(case["id"])
        preds[cid] = {
            "id": cid,
            "lead": bool(case["expected_is_lead"]),
            "urgency": "urgent" if case["expected_urgency"] == "URGENT" else "later",
            "category": case.get("expected_category") or "",
            "area": case.get("expected_area") or "",
            "confidence": 0.95,
            "reason": "offline mock prediction",
        }
        latencies.append(1.0)
    return preds, latencies, 0, 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate production Threads lead classifier")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--prompt", type=Path, default=DEFAULT_PROMPT)
    parser.add_argument(
        "--model",
        default=os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL,
    )
    parser.add_argument("--batch-size", type=int, default=5)
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--limit", type=int, default=0, help="Run only first N cases (0 = all)")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    parser.add_argument("--save-baseline", action="store_true")
    parser.add_argument("--report-md", type=Path, default=DEFAULT_REPORT_MD)
    parser.add_argument("--report-json", type=Path, default=DEFAULT_REPORT_JSON)
    parser.add_argument(
        "--min-urgent-recall",
        type=float,
        default=float(os.environ.get("EVAL_MIN_URGENT_RECALL", "0.90")),
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Offline schema and scoring verification without calling Gemini API",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    dataset = json.loads(args.dataset.read_text(encoding="utf-8"))
    schema_errors = validate_dataset(dataset)
    if schema_errors:
        print("Dataset schema validation failed:", file=sys.stderr)
        for err in schema_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    prompt_template = args.prompt.read_text(encoding="utf-8")
    if "{{NOW_WIB}}" not in prompt_template or "{{POSTS_JSON}}" not in prompt_template:
        print("Prompt template missing {{NOW_WIB}} or {{POSTS_JSON}}.", file=sys.stderr)
        return 1

    cases = dataset["cases"]
    if args.limit and args.limit > 0:
        cases = cases[: args.limit]

    ref_iso = str(dataset.get("reference_now_wib") or "").strip()
    now_wib = (
        datetime.fromisoformat(ref_iso).astimezone(WIB_TZ)
        if ref_iso
        else datetime.now(WIB_TZ)
    )

    if args.mock:
        predictions, latencies_ms, prompt_tokens, output_tokens = _run_mock_predictions(cases)
        mode = "mock"
    else:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not api_key:
            print("Missing GEMINI_API_KEY (use --mock for offline check).", file=sys.stderr)
            return 1

        predictions = {}
        latencies_ms = []
        prompt_tokens = 0
        output_tokens = 0
        batch_size = max(1, int(args.batch_size))
        ref_utc_ts = now_wib.strftime("%Y-%m-%dT%H:%M:%S+0700")

        for start in range(0, len(cases), batch_size):
            chunk = cases[start : start + batch_size]
            posts_payload = [
                {
                    "id": str(c["id"]),
                    "username": f"eval_{c['id']}",
                    "timestamp": ref_utc_ts,
                    "text": c["text"],
                }
                for c in chunk
            ]
            batch_res, meta = classify_batch_with_meta(
                api_key, args.model, prompt_template, posts_payload, now_wib
            )
            if batch_res is None:
                print(
                    f"Eval batch {start // batch_size + 1} failed: {meta.get('error')}",
                    file=sys.stderr,
                )
                return 1
            predictions.update(batch_res)
            per_post_ms = meta["latency_ms"] / len(chunk) if chunk else 0.0
            latencies_ms.extend([per_post_ms] * len(chunk))
            prompt_tokens += int(meta.get("prompt_tokens") or 0)
            output_tokens += int(meta.get("output_tokens") or 0)

            if start + batch_size < len(cases) and args.delay > 0:
                time.sleep(args.delay)
        mode = "live"

    in_price = _parse_optional_float("GEMINI_INPUT_USD_PER_1M")
    out_price = _parse_optional_float("GEMINI_OUTPUT_USD_PER_1M")

    report = score_predictions(
        cases,
        predictions,
        latencies_ms,
        prompt_tokens=prompt_tokens,
        output_tokens=output_tokens,
        input_usd_per_1m=in_price,
        output_usd_per_1m=out_price,
    )

    baseline = None
    if args.baseline and args.baseline.exists():
        baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
    report["regressions"] = compute_regressions(report["per_case"], baseline)
    report["meta"] = {
        "mode": mode,
        "model": args.model,
        "dataset": str(args.dataset.relative_to(REPO_ROOT))
        if args.dataset.is_relative_to(REPO_ROOT)
        else str(args.dataset),
        "generated_at_wib": datetime.now(WIB_TZ).strftime("%Y-%m-%d %H:%M WIB"),
    }

    md_text = render_markdown_report(
        report,
        model=args.model,
        mode=mode,
        min_urgent_recall=args.min_urgent_recall,
    )

    args.report_md.parent.mkdir(parents=True, exist_ok=True)
    args.report_md.write_text(md_text, encoding="utf-8")
    args.report_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    if args.save_baseline:
        baseline_payload = {
            "saved_at_wib": report["meta"]["generated_at_wib"],
            "model": args.model,
            "total_cases": report["total_cases"],
            "lead_detection": report["lead_detection"],
            "urgency": report["urgency"],
            "secondary": report["secondary"],
            "per_case": {
                cid: {
                    "passed": row["passed"],
                    "edge_case_tag": row["edge_case_tag"],
                    "predicted_is_lead": row["predicted_is_lead"],
                    "predicted_urgency": row["predicted_urgency"],
                }
                for cid, row in report["per_case"].items()
            },
        }
        args.baseline.parent.mkdir(parents=True, exist_ok=True)
        args.baseline.write_text(json.dumps(baseline_payload, indent=2) + "\n", encoding="utf-8")
        print(f"Saved baseline to {args.baseline}")

    print(md_text)

    if report["urgency"]["urgent_recall"] < args.min_urgent_recall:
        print(
            f"FAILED gate: urgent_recall={report['urgency']['urgent_recall']:.3f} "
            f"< min_urgent_recall={args.min_urgent_recall:.3f}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
