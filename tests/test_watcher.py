from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import refresh_token
import watch_threads

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestConfigIntegrity(unittest.TestCase):
    def test_florist_profile_and_prompt(self):
        profile_path = REPO_ROOT / "profiles" / "florist.json"
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        self.assertEqual(profile["id"], "florist")
        self.assertTrue(profile["enabled"])
        self.assertTrue(profile["skip_replies"])
        self.assertGreaterEqual(len(profile["queries"]), 10)

        prompt_path = REPO_ROOT / profile["prompt_file"]
        prompt_text = prompt_path.read_text(encoding="utf-8")
        self.assertEqual(prompt_text.count("{{NOW_WIB}}"), 1)
        self.assertEqual(prompt_text.count("{{POSTS_JSON}}"), 1)

    def test_clean_urls(self):
        self.assertEqual(
            watch_threads.THREADS_SEARCH_URL,
            "https://graph.threads.com/v1.0/keyword_search",
        )
        self.assertEqual(
            refresh_token.REFRESH_URL,
            "https://graph.threads.com/refresh_access_token",
        )
        self.assertEqual(watch_threads.TELEGRAM_API_BASE, "https://api.telegram.org")


class TestHelpers(unittest.TestCase):
    def test_format_wib_timestamp(self):
        self.assertEqual(
            watch_threads.format_wib_timestamp("2026-12-28T06:15:00+0000"),
            "28 Dec 2026, 13:15 WIB",
        )
        self.assertEqual(
            watch_threads.format_wib_timestamp("2026-12-28T06:15:00Z"),
            "28 Dec 2026, 13:15 WIB",
        )
        self.assertEqual(watch_threads.format_wib_timestamp("bad-ts"), "")

    def test_matches_always_alert_word_boundary(self):
        self.assertEqual(
            watch_threads.matches_always_alert("Ada yang pernah ke Twelf Cafe?", ["twelf"]),
            "twelf",
        )
        self.assertIsNone(
            watch_threads.matches_always_alert("Twelfth night flower", ["twelf"])
        )

    def test_format_alert_escapes_html_and_maps_urgency(self):
        msg = watch_threads.format_alert(
            "Florist Watcher",
            {
                "urgency": "urgent",
                "category": "Hand Bouquet",
                "area": "PIK",
                "reason": "English summary that should not be printed",
            },
            {
                "username": "buyer_1",
                "timestamp": "2026-12-28T06:15:00+0000",
                "text": "Cari florist <PIK> buat besok!",
                "permalink": "https://www.threads.com/@buyer_1/post/123",
            },
        )
        self.assertIn("<b>Tag:</b> 🔴 URGENT", msg)
        self.assertIn("<b>Area:</b> PIK", msg)
        self.assertIn("<b>Time &amp; Date:</b> 28 Dec 2026, 13:15 WIB", msg)
        self.assertIn("&lt;PIK&gt;", msg)
        self.assertNotIn("English summary", msg)
        self.assertIn('href="https://www.threads.com/@buyer_1/post/123"', msg)

        later_msg = watch_threads.format_alert(
            "Florist Watcher",
            {"urgency": "later", "category": "Workshop", "area": "BSD", "reason": "Future"},
            {"text": "Mau ikut workshop bulan depan"},
        )
        self.assertNotIn("Tag:", later_msg)
        self.assertNotIn("LATER", later_msg)
        self.assertIn("<b>Area:</b> BSD", later_msg)
        self.assertIn("Mau ikut workshop bulan depan", later_msg)


class TestRunProfileOffline(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp_dir.name)
        self.prompt_path = self.state_dir / "prompt.txt"
        self.prompt_path.write_text("Now: {{NOW_WIB}}\nPosts: {{POSTS_JSON}}", encoding="utf-8")
        self.profile = {
            "id": "florist",
            "name": "Florist Watcher",
            "enabled": True,
            "telegram_token_env": "TEST_TG_TOKEN",
            "telegram_chat_id_env": "TEST_TG_CHAT",
            "prompt_file": str(self.prompt_path),
            "skip_replies": True,
            "always_alert_terms": ["twelf"],
            "ignore_usernames": ["myshop"],
            "exclude_terms": ["loker"],
            "queries": ["q1", "q2"],
        }

    def tearDown(self):
        self.tmp_dir.cleanup()

    @patch.dict(os.environ, {"TEST_TG_TOKEN": "tok", "TEST_TG_CHAT": "123"}, clear=False)
    @patch("watch_threads.time.sleep", return_value=None)
    @patch("watch_threads.send_telegram")
    @patch("watch_threads.classify_batch")
    @patch("watch_threads.search_threads")
    def test_dedup_filtering_and_batching(
        self, mock_search, mock_classify, mock_telegram, _mock_sleep
    ):
        post_buyer = {
            "id": "101",
            "username": "buyer",
            "text": "Cari florist PIK buat besok",
            "timestamp": "2026-12-28T06:00:00+0000",
            "is_reply": False,
            "permalink": "https://www.threads.com/@buyer/post/101",
        }
        post_reply = {"id": "102", "username": "x", "text": "reply", "is_reply": True}
        post_own = {"id": "103", "username": "myshop", "text": "promo", "is_reply": False}
        post_excluded = {"id": "104", "username": "hr", "text": "loker florist", "is_reply": False}
        post_direct = {
            "id": "105",
            "username": "fan",
            "text": "Lagi di Twelf nih",
            "is_reply": False,
        }

        # Same post_buyer returned by both queries -> should be deduplicated
        mock_search.side_effect = [
            ([post_buyer, post_reply, post_own], None),
            ([post_buyer, post_excluded, post_direct], None),
        ]
        mock_classify.return_value = {
            "101": {
                "id": "101",
                "lead": True,
                "urgency": "urgent",
                "category": "Hand Bouquet",
                "area": "PIK",
                "reason": "Needs bouquet tomorrow in PIK",
            }
        }

        rc = watch_threads.run_profile(
            self.profile,
            threads_token="t",
            gemini_api_key="g",
            gemini_model="gemini-2.5-flash",
            seed_only=False,
            state_dir=self.state_dir,
        )
        self.assertEqual(rc, 0)
        # Only post_buyer should reach Gemini
        mock_classify.assert_called_once()
        sent_batch = mock_classify.call_args[0][3]
        self.assertEqual([p["id"] for p in sent_batch], ["101"])
        # Direct mention + buyer lead = 2 Telegram messages
        self.assertEqual(mock_telegram.call_count, 2)

        saved = watch_threads.load_state("florist", state_dir=self.state_dir)
        self.assertGreater(saved["last_run_unix"], 0)
        self.assertEqual(set(saved["seen_ids"]), {"101", "104", "105"})

    @patch.dict(os.environ, {"TEST_TG_TOKEN": "tok", "TEST_TG_CHAT": "123"}, clear=False)
    @patch("watch_threads.time.sleep", return_value=None)
    @patch("watch_threads.send_telegram")
    @patch("watch_threads.classify_batch")
    @patch("watch_threads.search_threads")
    def test_seed_only_skips_ai_and_telegram(
        self, mock_search, mock_classify, mock_telegram, _mock_sleep
    ):
        mock_search.side_effect = [
            ([{"id": "201", "text": "Cari florist"}], None),
            ([], None),
        ]
        rc = watch_threads.run_profile(
            self.profile,
            threads_token="t",
            gemini_api_key="",
            gemini_model="gemini-2.5-flash",
            seed_only=True,
            state_dir=self.state_dir,
        )
        self.assertEqual(rc, 0)
        mock_classify.assert_not_called()
        mock_telegram.assert_not_called()
        saved = watch_threads.load_state("florist", state_dir=self.state_dir)
        self.assertEqual(saved["seen_ids"], ["201"])

    @patch.dict(os.environ, {"TEST_TG_TOKEN": "tok", "TEST_TG_CHAT": "123"}, clear=False)
    @patch("watch_threads.time.sleep", return_value=None)
    @patch("watch_threads.send_telegram")
    @patch("watch_threads.search_threads")
    def test_fatal_token_error_alerts_and_exits_nonzero(
        self, mock_search, mock_telegram, _mock_sleep
    ):
        mock_search.return_value = ([], {"code": 190, "message": "Token expired"})
        rc = watch_threads.run_profile(
            self.profile,
            threads_token="t",
            gemini_api_key="g",
            gemini_model="gemini-2.5-flash",
            seed_only=False,
            state_dir=self.state_dir,
        )
        self.assertEqual(rc, 1)
        mock_telegram.assert_called_once()
        self.assertIn("code 190", mock_telegram.call_args[0][2])

    @patch("watch_threads.time.sleep", return_value=None)
    @patch("watch_threads.http_request")
    def test_classify_batch_retries_on_429(self, mock_http, _mock_sleep):
        payload_ok = json.dumps(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        [
                                            {
                                                "id": "1",
                                                "lead": False,
                                                "urgency": "later",
                                                "category": "Other",
                                                "area": "",
                                                "reason": "Promo",
                                            }
                                        ]
                                    )
                                }
                            ]
                        }
                    }
                ]
            }
        )
        mock_http.side_effect = [(429, "rate limit"), (200, payload_ok)]

        res = watch_threads.classify_batch(
            "key",
            "gemini-2.5-flash",
            "Now: {{NOW_WIB}}\n{{POSTS_JSON}}",
            [{"id": "1", "text": "Open PO buket"}],
            datetime(2026, 12, 28, 13, 0, tzinfo=watch_threads.WIB_TZ),
        )
        self.assertIsNotNone(res)
        self.assertIn("1", res)
        self.assertEqual(mock_http.call_count, 2)

    @patch.dict(os.environ, {"TEST_TG_TOKEN": "tok", "TEST_TG_CHAT": "123"}, clear=False)
    @patch("watch_threads.time.sleep", return_value=None)
    @patch("watch_threads.send_telegram")
    @patch("watch_threads.classify_batch")
    @patch("watch_threads.search_threads")
    def test_sample_mode_skips_meta_and_state_writes(
        self, mock_search, mock_classify, mock_telegram, _mock_sleep
    ):
        mock_classify.return_value = {
            "sample_urgent_1": {
                "id": "sample_urgent_1",
                "lead": True,
                "urgency": "urgent",
                "category": "Hand Bouquet",
                "area": "PIK",
                "reason": "Needs bouquet tomorrow",
            },
            "sample_later_2": {
                "id": "sample_later_2",
                "lead": True,
                "urgency": "later",
                "category": "Wedding / Event",
                "area": "BSD",
                "reason": "Wedding next month",
            },
            "sample_promo_3": {
                "id": "sample_promo_3",
                "lead": False,
                "urgency": "later",
                "category": "Other",
                "area": "",
                "reason": "Vendor promo",
            },
        }

        rc = watch_threads.run_profile(
            self.profile,
            threads_token="",
            gemini_api_key="g",
            gemini_model="gemini-2.5-flash",
            test_sample=True,
            state_dir=self.state_dir,
        )
        self.assertEqual(rc, 0)
        mock_search.assert_not_called()
        mock_classify.assert_called_once()
        self.assertEqual(mock_telegram.call_count, 2)
        first_msg = mock_telegram.call_args_list[0][0][2]
        second_msg = mock_telegram.call_args_list[1][0][2]
        self.assertIn("<b>🧪 TEST</b>", first_msg)
        self.assertIn("<b>Tag:</b> 🔴 URGENT", first_msg)
        self.assertIn("<b>🧪 TEST</b>", second_msg)
        self.assertNotIn("Tag:", second_msg)
        self.assertFalse((self.state_dir / "florist.json").exists())


class TestRefreshTokenOffline(unittest.TestCase):
    @patch.dict(
        os.environ,
        {
            "THREADS_ACCESS_TOKEN": "old_tok",
            "GH_SECRETS_PAT": "pat",
            "GITHUB_REPOSITORY": "calvinvinnn/threads-watcher",
        },
        clear=False,
    )
    @patch("refresh_token.subprocess.run")
    @patch("refresh_token.http_request")
    def test_refresh_token_uses_gh_secret_set(self, mock_http, mock_run):
        mock_http.return_value = (
            200,
            json.dumps({"access_token": "new_tok", "expires_in": 5184000}),
        )
        mock_run.return_value = MagicMock(returncode=0, stderr="")

        rc = refresh_token.main()
        self.assertEqual(rc, 0)
        mock_run.assert_called_once()
        args, kwargs = mock_run.call_args
        self.assertEqual(
            args[0],
            ["gh", "secret", "set", "THREADS_ACCESS_TOKEN", "--repo", "calvinvinnn/threads-watcher"],
        )
        self.assertEqual(kwargs["input"], "new_tok")
        self.assertEqual(kwargs["env"]["GH_TOKEN"], "pat")


if __name__ == "__main__":
    unittest.main()
