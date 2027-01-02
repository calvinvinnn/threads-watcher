from datetime import date, datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import apify_source
import classifier
from evals import run_eval, sync_false_positives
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


class TestFalsePositiveSync(unittest.TestCase):
    def test_anonymize_text_scrubs_all_pii(self):
        raw = (
            "Promo florist PIK DM @toko_bunga_jkt atau WA +62 812-3456-7890 / 081299988877 "
            "link wa.me/6281234567890 email sales@bungapik.id cek https://bungapik.id/katalog"
        )
        cleaned = sync_false_positives.anonymize_text(raw)
        self.assertNotIn("@toko_bunga_jkt", cleaned)
        self.assertNotIn("812-3456-7890", cleaned)
        self.assertNotIn("081299988877", cleaned)
        self.assertNotIn("wa.me", cleaned)
        self.assertNotIn("sales@bungapik.id", cleaned)
        self.assertNotIn("https://bungapik.id/katalog", cleaned)
        self.assertIn("@user", cleaned)
        self.assertIn("[PHONE]", cleaned)
        self.assertIn("[EMAIL]", cleaned)
        self.assertIn("[URL]", cleaned)

    def test_merge_false_positives_is_idempotent_and_valid(self):
        base_dataset = json.loads(run_eval.DEFAULT_DATASET.read_text(encoding="utf-8"))
        rows = [
            {
                "lead_id": "th_9001",
                "post_snippet": "Ready stock buket bunga PIK DM @florist_promo WA 081234567890!",
                "keyword_source": "florist pik",
                "reason": "Mistakenly flagged promo",
            },
            {
                "lead_id": "th_9002",
                "post_snippet": "Short",  # too short -> skipped
                "keyword_source": "florist pik",
            },
            {
                # Same anonymized text as th_9001 with different handle -> deduped
                "lead_id": "th_9003",
                "post_snippet": "Ready stock buket bunga PIK DM @other_shop WA 081299998888!",
                "keyword_source": "florist pik",
            },
        ]
        updated1, added1, skipped1 = sync_false_positives.merge_false_positives(base_dataset, rows)
        self.assertEqual(len(added1), 1)
        self.assertEqual(skipped1, 2)
        self.assertEqual(added1[0]["id"], "fp-001")
        self.assertFalse(added1[0]["expected_is_lead"])
        self.assertEqual(added1[0]["expected_urgency"], "NORMAL")
        self.assertEqual(added1[0]["edge_case_tag"], "prod_false_positive")
        self.assertNotIn("@florist_promo", added1[0]["text"])
        self.assertEqual(run_eval.validate_dataset(updated1), [])

        # Re-merging the exact same rows adds zero duplicates
        updated2, added2, skipped2 = sync_false_positives.merge_false_positives(updated1, rows)
        self.assertEqual(added2, [])
        self.assertEqual(skipped2, 3)
        self.assertEqual(len(updated2["cases"]), len(updated1["cases"]))

    def test_fetch_false_positives_parses_and_redacts_errors(self):
        def ok_http(_method, _url, **kwargs):
            self.assertEqual(kwargs["json_body"]["type"], "export_false_positives")
            return 200, json.dumps({"ok": True, "count": 1, "rows": [{"post_snippet": "Open PO florist BSD"}]})

        rows = sync_false_positives.fetch_false_positives(
            "https://script.google.com/macros/s/fake/exec",
            "super_secret_123",
            http_fn=ok_http,
        )
        self.assertEqual(len(rows), 1)

        def fail_http(_method, _url, **_kwargs):
            return 500, "Failed with super_secret_123"

        with self.assertRaises(RuntimeError) as ctx:
            sync_false_positives.fetch_false_positives(
                "https://script.google.com/macros/s/fake/exec",
                "super_secret_123",
                http_fn=fail_http,
            )
        self.assertNotIn("super_secret_123", str(ctx.exception))

    def test_sync_cli_dry_run_and_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            ds_path = Path(tmp) / "golden.json"
            fp_path = Path(tmp) / "fp.json"
            ds_path.write_text(run_eval.DEFAULT_DATASET.read_text(encoding="utf-8"), encoding="utf-8")
            fp_path.write_text(
                json.dumps(
                    {
                        "rows": [
                            {
                                "post_snippet": "Open PO bunga wisuda area Tangerang DM @bunga_test",
                                "keyword_source": "florist tangerang",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            orig_count = len(json.loads(ds_path.read_text(encoding="utf-8"))["cases"])

            rc_dry = sync_false_positives.main(
                ["--dataset", str(ds_path), "--from-json", str(fp_path), "--dry-run"]
            )
            self.assertEqual(rc_dry, 0)
            self.assertEqual(len(json.loads(ds_path.read_text(encoding="utf-8"))["cases"]), orig_count)

            rc_write = sync_false_positives.main(
                ["--dataset", str(ds_path), "--from-json", str(fp_path)]
            )
            self.assertEqual(rc_write, 0)
            after = json.loads(ds_path.read_text(encoding="utf-8"))
            self.assertEqual(len(after["cases"]), orig_count + 1)
            self.assertEqual(after["cases"][-1]["id"], "fp-001")


class TestApifySource(unittest.TestCase):
    def test_normalize_apify_item_builds_permalink_and_filters_empty(self):
        item = {
            "code": "DTabc123",
            "text": "Ada rekomen florist PIK besok?",
            "username": "@buyer_pik",
            "taken_at": 1798700000,
            "source_target": "florist",
        }
        norm = apify_source.normalize_apify_item(item)
        self.assertIsNotNone(norm)
        self.assertEqual(norm["id"], "DTabc123")
        self.assertEqual(norm["username"], "buyer_pik")
        self.assertEqual(norm["permalink"], "https://www.threads.com/@buyer_pik/post/DTabc123")
        self.assertEqual(norm["_keyword_source"], "florist")
        self.assertFalse(norm["is_reply"])
        self.assertTrue(norm["timestamp"].endswith("+0000"))

        # Repost with empty text should be skipped
        self.assertIsNone(apify_source.normalize_apify_item({"code": "X1", "text": "", "reposted_text": "foo"}))
        # Error rows should be skipped
        self.assertIsNone(apify_source.normalize_apify_item({"error": "rate limit"}))

    def test_search_threads_apify_payload_and_redaction(self):
        captured = {}

        def fake_http(method, url, **kwargs):
            captured["method"] = method
            captured["url"] = url
            captured["kwargs"] = kwargs
            return 200, json.dumps(
                [
                    {
                        "id": "p1",
                        "code": "C1",
                        "text": "Cari florist BSD besok",
                        "username": "u1",
                        "taken_at": 1798700000,
                        "source_target": "florist",
                    },
                    {
                        "id": "old",
                        "code": "C0",
                        "text": "Post lama banget",
                        "username": "u0",
                        "taken_at": 1700000000,
                        "source_target": "florist",
                    },
                ]
            )

        posts, err = apify_source.search_threads_apify(
            "apify_api_secret_token_xyz",
            ["florist", "buket bunga"],
            since_unix=1798690000,
            actor_id="pro100chok/threads-scraper-usage",
            limit_per_query=9,
            max_total_charge_usd=0.05,
            http_fn=fake_http,
        )
        self.assertIsNone(err)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["id"], "p1")
        self.assertIn("pro100chok~threads-scraper-usage/run-sync-get-dataset-items", captured["url"])
        self.assertEqual(captured["kwargs"]["headers"]["Authorization"], "Bearer apify_api_secret_token_xyz")
        self.assertEqual(captured["kwargs"]["params"]["maxTotalChargeUsd"], "0.05")
        self.assertEqual(captured["kwargs"]["json_body"]["targets"], ["florist", "buket bunga"])
        self.assertEqual(captured["kwargs"]["json_body"]["maxItems"], 9)

        # Error redacts Apify token
        def err_http(_m, _u, **_kw):
            return 401, json.dumps({"error": {"message": "Bad token apify_api_secret_token_xyz"}})

        posts_err, err_obj = apify_source.search_threads_apify(
            "apify_api_secret_token_xyz",
            ["florist"],
            since_unix=1798690000,
            http_fn=err_http,
        )
        self.assertEqual(posts_err, [])
        self.assertEqual(err_obj["http_status"], 401)
        self.assertNotIn("apify_api_secret_token_xyz", err_obj["message"])

    @patch.dict("os.environ", {"TEST_TG_TOKEN": "tok", "TEST_TG_CHAT": "123"}, clear=False)
    @patch("watch_threads.time.sleep", return_value=None)
    @patch("watch_threads.send_telegram")
    @patch("watch_threads.classify_batch")
    @patch("watch_threads.search_threads_apify")
    def test_run_profile_with_apify_source(
        self, mock_apify, mock_classify, mock_telegram, _mock_sleep
    ):
        with tempfile.TemporaryDirectory() as tmp:
            prompt_path = Path(tmp) / "prompt.txt"
            prompt_path.write_text("Now: {{NOW_WIB}}\nPosts: {{POSTS_JSON}}", encoding="utf-8")
            profile = {
                "id": "florist",
                "name": "Florist Watcher",
                "enabled": True,
                "data_source": "apify",
                "telegram_token_env": "TEST_TG_TOKEN",
                "telegram_chat_id_env": "TEST_TG_CHAT",
                "prompt_file": str(prompt_path),
                "skip_replies": True,
                "apify": {
                    "actor": "pro100chok/threads-scraper-usage",
                    "limit_per_query": 9,
                    "max_total_charge_usd": 0.05,
                    "queries": ["florist", "buket bunga"],
                },
                "queries": ["fallback_meta_query"],
            }
            mock_apify.return_value = (
                [
                    {
                        "id": "ap1",
                        "username": "buyer_pik",
                        "text": "Rekomen florist PIK dong buat besok",
                        "timestamp": "2026-12-31T06:00:00+0000",
                        "is_reply": False,
                        "permalink": "https://www.threads.com/@buyer_pik/post/ap1",
                        "_keyword_source": "florist",
                    }
                ],
                None,
            )
            mock_classify.return_value = {
                "ap1": {
                    "id": "ap1",
                    "lead": True,
                    "urgency": "urgent",
                    "category": "Hand Bouquet",
                    "area": "PIK",
                    "reason": "Buyer looking for PIK florist tomorrow",
                }
            }
            rc = watch_threads.run_profile(
                profile,
                threads_token="",
                apify_token="apify_tok",
                gemini_api_key="gem_key",
                gemini_model="gemini-3.5-flash-lite",
                state_dir=Path(tmp),
            )
            self.assertEqual(rc, 0)
            mock_apify.assert_called_once()
            self.assertEqual(mock_apify.call_args[0][1], ["florist", "buket bunga"])
            mock_telegram.assert_called_once()


class TestMultiProfileTagsAndTwelf(unittest.TestCase):
    def test_florist_and_twelf_profiles_and_tags(self):
        repo_root = Path(__file__).resolve().parent.parent
        florist = json.loads((repo_root / "profiles" / "florist.json").read_text(encoding="utf-8"))
        twelf = json.loads((repo_root / "profiles" / "twelf.json").read_text(encoding="utf-8"))

        # Florist displays Need Reply, spam_only (❌), and hides CRM link in Telegram
        self.assertEqual(florist["tag_labels"]["urgent"], "💬 Need Reply")
        self.assertEqual(florist["telegram_buttons"], "spam_only")
        self.assertFalse(florist["show_crm_link"])
        spam_markup = watch_threads.build_lead_reply_markup("th_1", mode="spam_only")
        self.assertEqual([b["text"] for b in spam_markup["inline_keyboard"][0]], ["❌"])
        self.assertEqual(spam_markup["inline_keyboard"][0][0]["callback_data"], "spam:th_1")
        florist_msg = watch_threads.format_alert(
            florist["name"],
            {"urgency": "urgent", "area": "PIK"},
            {"id": "1", "text": "Butuh buket besok"},
            tag_labels=florist["tag_labels"],
        )
        self.assertIn("<b>Tag:</b> 💬 Need Reply", florist_msg)
        self.assertNotIn("Open CRM Sheet", florist_msg)
        self.assertNotIn("Lead ID:", florist_msg)

        # TWELF starts disabled, claim-only, no Sheets, Need Reply for BSD cafe leads
        self.assertFalse(twelf["enabled"])
        self.assertFalse(twelf["sheets_enabled"])
        self.assertEqual(twelf["telegram_buttons"], "claim_only")
        self.assertEqual(twelf["apify"]["queries"], ["twelf cafe", "cafe bsd"])
        prompt_text = (repo_root / twelf["prompt_file"]).read_text(encoding="utf-8")
        self.assertEqual(prompt_text.count("{{NOW_WIB}}"), 1)
        self.assertEqual(prompt_text.count("{{POSTS_JSON}}"), 1)

        twelf_lead_msg = watch_threads.format_alert(
            twelf["name"],
            {"urgency": "urgent", "area": "BSD"},
            {"id": "2", "text": "Rekomendasi cafe di BSD dong"},
            tag_labels=twelf["tag_labels"],
        )
        self.assertIn("<b>Tag:</b> 💬 Need Reply", twelf_lead_msg)

        twelf_mention_msg = watch_threads.format_alert(
            twelf["name"],
            {"urgency": "later", "area": "BSD"},
            {"id": "3", "text": "Twelf cafe lagi dibangun ya di BSD?"},
            tag_labels=twelf["tag_labels"],
        )
        self.assertNotIn("Tag:", twelf_mention_msg)

        # Claim-only button markup has only Claim (no Paid / ❌)
        markup = watch_threads.build_lead_reply_markup("th_2", mode="claim_only")
        row = markup["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in row], ["Claim"])
        self.assertEqual(row[0]["callback_data"], "claim_only:th_2")

    @patch.dict("os.environ", {"TWELF_TELEGRAM_TOKEN": "tw_tok", "TWELF_TELEGRAM_CHAT_ID": "999"}, clear=False)
    @patch("watch_threads.time.sleep", return_value=None)
    @patch("watch_threads._log_lead_to_sheets")
    @patch("watch_threads.send_telegram")
    @patch("watch_threads.classify_batch")
    @patch("watch_threads.search_threads_apify")
    def test_twelf_profile_skips_sheets_and_sends_claim_only(
        self, mock_apify, mock_classify, mock_telegram, mock_sheets, _mock_sleep
    ):
        repo_root = Path(__file__).resolve().parent.parent
        twelf = json.loads((repo_root / "profiles" / "twelf.json").read_text(encoding="utf-8"))
        twelf["enabled"] = True
        twelf["prompt_file"] = str(repo_root / twelf["prompt_file"])

        mock_apify.return_value = (
            [
                {
                    "id": "tw1",
                    "username": "coffee_lover",
                    "text": "Ada rekomen cafe buat wfc di BSD gak?",
                    "timestamp": "2026-12-31T10:00:00+0000",
                    "is_reply": False,
                    "permalink": "https://www.threads.com/@coffee_lover/post/tw1",
                    "_keyword_source": "cafe bsd",
                }
            ],
            None,
        )
        mock_classify.return_value = {
            "tw1": {
                "id": "tw1",
                "lead": True,
                "urgency": "urgent",
                "category": "BSD Cafe Lead",
                "area": "BSD",
                "reason": "Asking for BSD cafe recommendation",
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            rc = watch_threads.run_profile(
                twelf,
                threads_token="",
                apify_token="apify_tok",
                gemini_api_key="gem_key",
                gemini_model="gemini-3.5-flash-lite",
                sheets_webhook_url="https://script.google.com/macros/s/fake/exec",
                sheets_webhook_secret="sec",
                sheets_view_url="https://docs.google.com/spreadsheets/d/abc",
                state_dir=Path(tmp),
            )
        self.assertEqual(rc, 0)
        mock_sheets.assert_not_called()
        mock_telegram.assert_called_once()
        sent_text = mock_telegram.call_args[0][2]
        sent_markup = mock_telegram.call_args[1]["reply_markup"]
        self.assertIn("<b>Tag:</b> 💬 Need Reply", sent_text)
        self.assertNotIn("Open CRM Sheet", sent_text)
        self.assertNotIn("Lead ID:", sent_text)
        self.assertEqual([b["text"] for b in sent_markup["inline_keyboard"][0]], ["Claim"])


if __name__ == "__main__":
    unittest.main()
