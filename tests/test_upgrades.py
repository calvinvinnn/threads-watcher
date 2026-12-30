from datetime import date, datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import classifier
from evals import run_eval
import healthcheck
import sheets_client
import watch_threads


class TestDeterminismAndRedaction(unittest.TestCase):
    def test_make_lead_id_is_deterministic(self):
        id1 = classifier.make_lead_id("18055123456789")
        id2 = classifier.make_lead_id("18055123456789")
        self.assertEqual(id1, "th_18055123456789")
        self.assertEqual(id1, id2)
        # Idempotent if already prefixed
        self.assertEqual(classifier.make_lead_id("th_18055123456789"), "th_18055123456789")
        # Fallback deterministic hash when post_id missing
        fallback1 = classifier.make_lead_id("", "https://www.threads.com/@a/post/xyz")
        fallback2 = classifier.make_lead_id("", "https://www.threads.com/@a/post/xyz")
        self.assertEqual(fallback1, fallback2)
        self.assertTrue(fallback1.startswith("th_"))

    def test_redact_secrets_scrubs_known_and_pattern_tokens(self):
        raw = (
            "Error calling https://api.telegram.org/bot123456:AAHsecretTokenValue/sendMessage "
            "with key=AQ.Ab8RN6SuperSecretKeyValue12345 and secret=my_webhook_secret_99"
        )
        redacted = classifier.redact_secrets(raw, ("my_webhook_secret_99",))
        self.assertNotIn("AAHsecretTokenValue", redacted)
        self.assertNotIn("AQ.Ab8RN6SuperSecretKeyValue12345", redacted)
        self.assertNotIn("my_webhook_secret_99", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_normalize_urgency_tier(self):
        self.assertEqual(classifier.normalize_urgency_tier("urgent"), "URGENT")
        self.assertEqual(classifier.normalize_urgency_tier("URGENT"), "URGENT")
        self.assertEqual(classifier.normalize_urgency_tier("later"), "NORMAL")
        self.assertEqual(classifier.normalize_urgency_tier("normal"), "NORMAL")
        self.assertEqual(classifier.normalize_urgency_tier(""), "NORMAL")


class TestSheetsClient(unittest.TestCase):
    def test_build_lead_payload_schema_and_truncation(self):
        long_text = "Cari florist PIK " + ("banget " * 60)
        payload = sheets_client.build_lead_payload(
            profile_id="florist",
            post={
                "id": "998877",
                "permalink": "https://www.threads.com/@u/post/998877",
                "text": long_text,
                "_keyword_source": "florist pik",
            },
            result={
                "lead": True,
                "urgency": "urgent",
                "category": "Hand Bouquet",
                "area": "PIK",
                "confidence": 0.94,
                "reason": "Urgent bouquet request in PIK",
            },
            detected_at=datetime(2026, 12, 28, 14, 5, tzinfo=classifier.WIB_TZ),
        )
        self.assertEqual(payload["lead_id"], "th_998877")
        self.assertEqual(payload["detected_at_wib"], "2026-12-28 14:05")
        self.assertEqual(payload["keyword_source"], "florist pik")
        self.assertEqual(payload["urgency_tier"], "URGENT")
        self.assertEqual(payload["confidence"], 0.94)
        self.assertEqual(payload["status"], "New")
        self.assertLessEqual(len(payload["post_snippet"]), sheets_client.MAX_SNIPPET_LEN)

    def test_post_webhook_skips_when_unset(self):
        ok, status, _ = sheets_client.post_webhook("", "", {"lead_id": "th_1"})
        self.assertFalse(ok)
        self.assertEqual(status, "skipped")

    @patch("sheets_client.time.sleep", return_value=None)
    def test_post_webhook_retries_on_5xx_and_succeeds(self, _mock_sleep):
        calls = []

        def fake_http(method, url, **kwargs):
            calls.append((method, url, kwargs))
            if len(calls) == 1:
                return 503, "temporarily unavailable"
            return 200, json.dumps({"ok": True, "status": "inserted"})

        ok, status, detail = sheets_client.post_webhook(
            "https://script.google.com/macros/s/fake/exec",
            "top_secret_val",
            {"type": "lead", "lead_id": "th_1"},
            http_fn=fake_http,
        )
        self.assertTrue(ok)
        self.assertEqual(status, "inserted")
        self.assertEqual(detail, "")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][2]["json_body"]["secret"], "top_secret_val")

    def test_format_alert_includes_compact_crm_metadata_and_sheet_link(self):
        post = {
            "id": "555",
            "username": "buyer_bsd",
            "timestamp": "2026-12-28T06:00:00+0000",
            "text": "Cari florist BSD minggu depan",
            "permalink": "https://www.threads.com/@buyer_bsd/post/555",
            "_keyword_source": "florist bsd",
        }
        result = {"urgency": "later", "category": "Hand Bouquet", "area": "BSD", "reason": "Hidden"}

        # Without Sheets configured -> no Lead ID clutter
        clean_msg = watch_threads.format_alert("Florist Watcher", result, post)
        self.assertNotIn("Lead ID:", clean_msg)
        self.assertNotIn("Tag:", clean_msg)
        self.assertNotIn("Hidden", clean_msg)
        self.assertIn("<b>Keyword:</b> florist bsd", clean_msg)

        # With Sheets configured -> shows Lead ID + CRM Sheet link
        crm_msg = watch_threads.format_alert(
            "Florist Watcher",
            result,
            post,
            sheets_view_url="https://docs.google.com/spreadsheets/d/abc123",
            include_lead_id=True,
        )
        self.assertIn("<b>Lead ID:</b> <code>th_555</code>", crm_msg)
        self.assertIn('href="https://docs.google.com/spreadsheets/d/abc123"', crm_msg)

    def test_build_lead_reply_markup_buttons(self):
        markup = watch_threads.build_lead_reply_markup("th_18055123456789")
        row = markup["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in row], ["Claim", "Paid", "❌"])
        self.assertEqual(row[0]["callback_data"], "claim:th_18055123456789")
        self.assertEqual(row[1]["callback_data"], "paid:th_18055123456789")
        self.assertEqual(row[2]["callback_data"], "spam:th_18055123456789")
        for btn in row:
            self.assertLessEqual(len(btn["callback_data"].encode("utf-8")), 64)


class TestHealthcheckLogic(unittest.TestCase):
    def test_token_expiry_schedule(self):
        today = date(2026, 12, 30)

        # Unset -> silent (no daily spam)
        r_unset = healthcheck.evaluate_token_expiry("", today)
        self.assertFalse(r_unset["should_alert"])
        self.assertEqual(r_unset["status"], "unset")

        # >10 days -> silent
        r_ok = healthcheck.evaluate_token_expiry("2027-01-20", today)
        self.assertFalse(r_ok["should_alert"])
        self.assertEqual(r_ok["days_remaining"], 21)

        # Exactly 10 days -> alert
        r_10 = healthcheck.evaluate_token_expiry("2027-01-09", today)
        self.assertTrue(r_10["should_alert"])
        self.assertEqual(r_10["status"], "warning_10d")

        # 7 days -> silent (alerts only at 10d and <=5d)
        r_7 = healthcheck.evaluate_token_expiry("2027-01-06", today)
        self.assertFalse(r_7["should_alert"])

        # 5 days and 1 day -> daily warning
        for target in ("2027-01-04", "2026-12-31"):
            r_soon = healthcheck.evaluate_token_expiry(target, today)
            self.assertTrue(r_soon["should_alert"])
            self.assertEqual(r_soon["status"], "warning_soon")

        # 0 days and expired -> urgent expired alert
        for target in ("2026-12-30", "2026-12-28"):
            r_exp = healthcheck.evaluate_token_expiry(target, today)
            self.assertTrue(r_exp["should_alert"])
            self.assertEqual(r_exp["status"], "expired")
            self.assertIn("URGENT", r_exp["message"])

        # Malformed date -> alert
        r_bad = healthcheck.evaluate_token_expiry("30-12-2026", today)
        self.assertTrue(r_bad["should_alert"])
        self.assertEqual(r_bad["status"], "invalid")

    def test_stale_run_and_consecutive_failure_detection(self):
        now = datetime(2026, 12, 30, 2, 0, tzinfo=timezone.utc)

        # Healthy recent success
        healthy = healthcheck.evaluate_watcher_runs(
            [
                {"status": "completed", "conclusion": "success", "updated_at": "2026-12-30T00:00:00Z"},
            ],
            now,
        )
        self.assertTrue(healthy["healthy"])
        self.assertFalse(healthy["should_alert"])

        # Stale (>24h since last success)
        stale = healthcheck.evaluate_watcher_runs(
            [
                {"status": "completed", "conclusion": "success", "updated_at": "2026-12-28T20:00:00Z"},
            ],
            now,
            max_hours_since_success=24.0,
        )
        self.assertFalse(stale["healthy"])
        self.assertTrue(stale["should_alert"])
        self.assertGreater(stale["hours_since_success"], 24.0)

        # 2 consecutive recent failures even if success was 6h ago
        consec = healthcheck.evaluate_watcher_runs(
            [
                {"status": "completed", "conclusion": "failure", "updated_at": "2026-12-30T01:00:00Z"},
                {"status": "completed", "conclusion": "timed_out", "updated_at": "2026-12-29T23:00:00Z"},
                {"status": "completed", "conclusion": "success", "updated_at": "2026-12-29T20:00:00Z"},
            ],
            now,
            max_consecutive_failures=2,
        )
        self.assertFalse(consec["healthy"])
        self.assertEqual(consec["consecutive_failures"], 2)


class TestEvalScoringAndRegressions(unittest.TestCase):
    def test_golden_dataset_validates_cleanly(self):
        dataset = json.loads(run_eval.DEFAULT_DATASET.read_text(encoding="utf-8"))
        errors = run_eval.validate_dataset(dataset)
        self.assertEqual(errors, [])
        self.assertGreaterEqual(len(dataset["cases"]), 40)
        self.assertLessEqual(len(dataset["cases"]), 50)

    def test_scoring_math_and_regressions(self):
        cases = [
            {
                "id": "c1",
                "text": "Urgent bouquet besok",
                "keyword_source": "florist bsd",
                "expected_is_lead": True,
                "expected_urgency": "URGENT",
                "expected_area": "BSD",
                "expected_category": "Hand Bouquet",
                "edge_case_tag": "urgent",
                "notes": "",
            },
            {
                "id": "c2",
                "text": "Urgent bouquet lusa",
                "keyword_source": "florist pik",
                "expected_is_lead": True,
                "expected_urgency": "URGENT",
                "expected_area": "PIK",
                "expected_category": "Hand Bouquet",
                "edge_case_tag": "urgent_lusa",
                "notes": "",
            },
            {
                "id": "c3",
                "text": "Open PO ready stock",
                "keyword_source": "florist pik",
                "expected_is_lead": False,
                "expected_urgency": "NORMAL",
                "expected_area": "",
                "expected_category": "",
                "edge_case_tag": "ad",
                "notes": "",
            },
            {
                "id": "c4",
                "text": "Bunga bank naik",
                "keyword_source": "bunga",
                "expected_is_lead": False,
                "expected_urgency": "NORMAL",
                "expected_area": "",
                "expected_category": "",
                "edge_case_tag": "homonym",
                "notes": "",
            },
        ]
        preds = {
            "c1": {"id": "c1", "lead": True, "urgency": "urgent", "area": "BSD City", "category": "Hand Bouquet", "reason": "ok"},
            "c2": {"id": "c2", "lead": True, "urgency": "later", "area": "PIK", "category": "Hand Bouquet", "reason": "missed urgency"},
            "c3": {"id": "c3", "lead": True, "urgency": "later", "area": "PIK", "category": "Hand Bouquet", "reason": "false positive"},
            "c4": {"id": "c4", "lead": False, "urgency": "later", "area": "", "category": "", "reason": "homonym"},
        }
        report = run_eval.score_predictions(
            cases,
            preds,
            [100.0, 200.0, 300.0, 400.0],
            prompt_tokens=4000,
            output_tokens=400,
            input_usd_per_1m=0.10,
            output_usd_per_1m=0.40,
        )
        ld = report["lead_detection"]
        self.assertEqual((ld["tp"], ld["fp"], ld["tn"], ld["fn"]), (2, 1, 1, 0))
        self.assertAlmostEqual(ld["accuracy"], 0.75)
        self.assertAlmostEqual(ld["precision"], round(2 / 3, 4))
        self.assertAlmostEqual(ld["recall"], 1.0)
        self.assertEqual(report["urgency"]["urgent_recall"], 0.5)
        self.assertEqual(report["urgency"]["missed_urgent_ids"], ["c2"])
        self.assertEqual(report["performance"]["estimated_usd_per_1k_posts"], 0.14)

        baseline = {
            "per_case": {
                "c1": {"passed": True},
                "c2": {"passed": True},
                "c3": {"passed": False},
                "c4": {"passed": False},
            }
        }
        reg = run_eval.compute_regressions(report["per_case"], baseline)
        self.assertEqual([x["id"] for x in reg["pass_to_fail"]], ["c2"])
        self.assertEqual([x["id"] for x in reg["fail_to_pass"]], ["c4"])

    def test_eval_cli_mock_mode_writes_reports_and_passes_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            md_path = Path(tmp) / "report.md"
            json_path = Path(tmp) / "report.json"
            rc = run_eval.main(
                ["--mock", "--report-md", str(md_path), "--report-json", str(json_path)]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(md_path.exists())
            self.assertTrue(json_path.exists())
            data = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(data["urgency"]["urgent_recall"], 1.0)


if __name__ == "__main__":
    unittest.main()
