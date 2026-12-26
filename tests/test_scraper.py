import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import scraper


class TestTokenRefreshAndAuth(unittest.TestCase):
    @patch("scraper.requests.post")
    def test_refresh_access_token_success(self, mock_post: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "token": "access-123",
            "refreshToken": "refresh-456",
            "expiresIn": 3600,
        }
        mock_post.return_value = mock_resp

        access, new_refresh = scraper.refresh_access_token("old-refresh")
        self.assertEqual(access, "access-123")
        self.assertEqual(new_refresh, "refresh-456")

    @patch("scraper.requests.post")
    def test_refresh_access_token_failure_raises_auth_error(self, mock_post: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_post.return_value = mock_resp

        with self.assertRaises(scraper.AuthError):
            scraper.refresh_access_token("expired-refresh")

    @patch("scraper.time.sleep")
    @patch("scraper.requests.post")
    def test_refresh_access_token_retries_on_500(
        self,
        mock_post: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        err_resp = MagicMock()
        err_resp.status_code = 500
        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {
            "token": "access-ok",
            "refreshToken": "refresh-ok",
        }
        mock_post.side_effect = [err_resp, ok_resp]

        access, new_refresh = scraper.refresh_access_token("old-refresh")
        self.assertEqual(access, "access-ok")
        self.assertEqual(new_refresh, "refresh-ok")
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once_with(2)

    @patch("scraper.upsert_status_message")
    @patch("scraper.send_telegram_message")
    @patch("scraper.fetch_all_jobs")
    @patch("scraper.refresh_access_token")
    def test_main_writes_rotated_refresh_token(
        self,
        mock_refresh: MagicMock,
        mock_fetch: MagicMock,
        mock_send: MagicMock,
        mock_status: MagicMock,
    ) -> None:
        mock_refresh.return_value = ("access-123", "rotated-999")
        mock_fetch.return_value = []
        mock_status.return_value = 777

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            token_out = tmp / "new_token.txt"
            state_path = tmp / "seen_jobs.json"

            env = {
                "NSWS_REFRESH_TOKEN": "initial-refresh",
                "TELEGRAM_BOT_TOKEN": "bot-token",
                "TELEGRAM_CHAT_ID": "12345",
                "NEW_REFRESH_TOKEN_OUTPUT": str(token_out),
                "STATE_PATH": str(state_path),
            }
            with patch.dict(os.environ, env, clear=True):
                rc = scraper.main()

            self.assertEqual(rc, 0)
            self.assertEqual(token_out.read_text(encoding="utf-8"), "rotated-999")
            mock_send.assert_not_called()
            mock_status.assert_called_once()

    @patch("scraper.upsert_status_message")
    @patch("scraper.send_telegram_message")
    @patch("scraper.refresh_access_token", side_effect=scraper.AuthError("expired"))
    def test_main_auth_failure_updates_status_message(
        self,
        _mock_refresh: MagicMock,
        mock_send: MagicMock,
        mock_status: MagicMock,
    ) -> None:
        mock_status.return_value = 888
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "seen_jobs.json"
            state_path.write_text(
                json.dumps({"seen_ids": ["J1"], "status_message_id": 888, "last_run_utc": "t1"}),
                encoding="utf-8",
            )
            env = {
                "NSWS_REFRESH_TOKEN": "expired-token",
                "TELEGRAM_BOT_TOKEN": "bot-token",
                "TELEGRAM_CHAT_ID": "12345",
                "STATE_PATH": str(state_path),
            }
            with patch.dict(os.environ, env, clear=True):
                rc = scraper.main()

        self.assertEqual(rc, 1)
        mock_send.assert_not_called()
        mock_status.assert_called_once()
        status_text = mock_status.call_args[0][2]
        self.assertIn("Authentication Failed", status_text)
        self.assertIn("expired", status_text)


class TestPagination(unittest.TestCase):
    @patch("scraper.requests.post")
    def test_fetch_all_jobs_multi_page(self, mock_post: MagicMock) -> None:
        page0 = MagicMock()
        page0.status_code = 200
        page0.json.return_value = {
            "data": {
                "data": [{"jobRefId": "J1"}, {"jobRefId": "J2"}],
                "totalSize": 3,
                "pageNumber": 0,
                "pageSize": 2,
                "dataSize": 2,
            }
        }
        page1 = MagicMock()
        page1.status_code = 200
        page1.json.return_value = {
            "data": {
                "data": [{"jobRefId": "J3"}],
                "totalSize": 3,
                "pageNumber": 1,
                "pageSize": 2,
                "dataSize": 1,
            }
        }
        mock_post.side_effect = [page0, page1]

        jobs = scraper.fetch_all_jobs("access-token", filter_type="both", window_size=2)
        self.assertEqual([j["jobRefId"] for j in jobs], ["J1", "J2", "J3"])
        self.assertEqual(mock_post.call_count, 2)
        for call in mock_post.call_args_list:
            self.assertEqual(call.kwargs["json"]["context"], "SEARCH")

    @patch("scraper.upsert_status_message")
    @patch("scraper.fetch_all_jobs")
    @patch("scraper.refresh_access_token")
    def test_refresh_only_mode_saves_new_status_id_and_skips_unchanged_state(
        self,
        mock_refresh: MagicMock,
        mock_fetch: MagicMock,
        mock_status: MagicMock,
    ) -> None:
        mock_refresh.return_value = ("access-123", "rotated-keepalive")
        mock_status.return_value = 555

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            token_out = tmp / "new_token.txt"
            state_path = tmp / "seen_jobs.json"

            env = {
                "NSWS_REFRESH_TOKEN": "initial-refresh",
                "TELEGRAM_BOT_TOKEN": "bot-token",
                "TELEGRAM_CHAT_ID": "12345",
                "NEW_REFRESH_TOKEN_OUTPUT": str(token_out),
                "STATE_PATH": str(state_path),
            }
            with patch.dict(os.environ, env, clear=True):
                rc = scraper.main(["--refresh-only"])

            self.assertEqual(rc, 0)
            self.assertEqual(token_out.read_text(encoding="utf-8"), "rotated-keepalive")
            mock_fetch.assert_not_called()
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["status_message_id"], 555)

            # Second run with same status_message_id should not rewrite state file
            state_path.write_text(
                json.dumps({"seen_ids": ["A"], "status_message_id": 555, "last_run_utc": "fixed"}),
                encoding="utf-8",
            )
            with patch.dict(os.environ, env, clear=True):
                rc2 = scraper.main(["--refresh-only"])
            self.assertEqual(rc2, 0)
            saved2 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved2["last_run_utc"], "fixed")

    @patch("scraper.send_telegram_message")
    @patch("scraper.requests.post")
    def test_upsert_status_message_edits_existing_and_falls_back(
        self,
        mock_post: MagicMock,
        mock_send: MagicMock,
    ) -> None:
        edit_ok = MagicMock()
        edit_ok.status_code = 200
        edit_ok.json.return_value = {"ok": True}
        mock_post.return_value = edit_ok

        res_id = scraper.upsert_status_message("bot", "chat", "hello", 101)
        self.assertEqual(res_id, 101)
        mock_send.assert_not_called()
        self.assertIn("editMessageText", mock_post.call_args[0][0])

        # Fallback to sendMessage if editMessageText fails
        edit_fail = MagicMock()
        edit_fail.status_code = 400
        edit_fail.text = "Bad Request: message to edit not found"
        mock_post.return_value = edit_fail
        mock_send.return_value = 202

        res_id2 = scraper.upsert_status_message("bot", "chat", "hello", 101)
        self.assertEqual(res_id2, 202)
        mock_send.assert_called_once_with("bot", "chat", "hello")


class TestFormattingAndChunking(unittest.TestCase):
    def test_format_regular_job_escapes_html(self) -> None:
        job = {
            "jobRefId": "NSWS-101",
            "jobTitle": "Lab <Assistant> & Tutor",
            "paymentType": "PT_TIMESHEET",
            "departmentName": "School of Computing",
            "jobPosterName": "Prof & Dr Tan",
            "jobStartDate": "2027-01-10T00:00:00Z",
            "jobEndDate": "2027-04-30T00:00:00Z",
            "jobVenue": "COM1 <Basement>",
            "jobDescription": "Help with CS1010 <labs> & grading.",
        }
        formatted = scraper.format_job_html(job)
        self.assertIn("<b>[Job] Lab &lt;Assistant&gt; &amp; Tutor</b>", formatted)
        self.assertIn("<code>NSWS-101</code>", formatted)
        self.assertIn("School of Computing — Prof &amp; Dr Tan", formatted)
        self.assertIn("Period: 2027-01-10 to 2027-04-30", formatted)
        self.assertIn("Location: COM1 &lt;Basement&gt;", formatted)
        self.assertIn("Help with CS1010 &lt;labs&gt; &amp; grading.", formatted)
        self.assertIn(
            '<a href="https://inetapps.nus.edu.sg/nsws/app/student/browse-jobs/view-listing/NSWS-101">View on NSWS</a>',
            formatted,
        )

    def test_format_research_recruitment(self) -> None:
        job = {
            "jobRefId": "REC-202",
            "jobTitle": "Memory & Attention Study",
            "paymentType": "PT_RECRUITMENT",
            "jobPosterName": "Psychology Lab",
            "compensation": "$20 / hour",
            "recruitmentRemark": "1 hour session <in-person>",
            "jobVenue": "AS4",
            "jobDescription": "Participants needed for cognitive tasks.",
        }
        formatted = scraper.format_job_html(job)
        self.assertIn("<b>[Research] Memory &amp; Attention Study</b>", formatted)
        self.assertIn("Compensation: $20 / hour", formatted)
        self.assertIn("Details: 1 hour session &lt;in-person&gt;", formatted)
        self.assertNotIn("Period:", formatted)

    def test_build_message_chunks_stays_under_telegram_limit(self) -> None:
        jobs = [
            {
                "jobRefId": f"JOB-{i}",
                "jobTitle": f"Student Assistant Role {i}",
                "paymentType": "PT_DELIVERABLES",
                "jobDescription": "A" * 240,
            }
            for i in range(30)
        ]
        chunks = scraper.build_message_chunks(jobs, header="<b>Header</b>", max_len=4000)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLess(len(chunk), 4096)


class TestDiffAndInitialLimit(unittest.TestCase):
    @patch("scraper.upsert_status_message", return_value=99)
    @patch("scraper.send_telegram_message")
    @patch("scraper.fetch_all_jobs")
    @patch("scraper.refresh_access_token")
    def test_initial_run_caps_sent_but_saves_all(
        self,
        mock_refresh: MagicMock,
        mock_fetch: MagicMock,
        mock_send: MagicMock,
        _mock_status: MagicMock,
    ) -> None:
        mock_refresh.return_value = ("access-123", None)
        mock_fetch.return_value = [
            {"jobRefId": f"ID-{i:02d}", "jobTitle": f"Job {i}", "paymentType": "PT_TIMESHEET"}
            for i in range(15)
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "seen_jobs.json"
            env = {
                "NSWS_REFRESH_TOKEN": "refresh",
                "TELEGRAM_BOT_TOKEN": "bot",
                "TELEGRAM_CHAT_ID": "chat",
                "INITIAL_SEND_LIMIT": "5",
                "STATE_PATH": str(state_path),
            }
            with patch.dict(os.environ, env, clear=True):
                rc = scraper.main()

            self.assertEqual(rc, 0)
            mock_send.assert_called_once()
            sent_text = mock_send.call_args[0][2]
            self.assertIn("Showing 5 of 15 existing listings", sent_text)
            self.assertIn("ID-00", sent_text)
            self.assertIn("ID-04", sent_text)
            self.assertNotIn("ID-05", sent_text)

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["seen_ids"]), 15)

    @patch("scraper.upsert_status_message", return_value=99)
    @patch("scraper.send_telegram_message")
    @patch("scraper.fetch_all_jobs")
    @patch("scraper.refresh_access_token")
    def test_subsequent_run_only_sends_unseen_jobs(
        self,
        mock_refresh: MagicMock,
        mock_fetch: MagicMock,
        mock_send: MagicMock,
        _mock_status: MagicMock,
    ) -> None:
        mock_refresh.return_value = ("access-123", None)
        mock_fetch.return_value = [
            {"jobRefId": "OLD-1", "jobTitle": "Old Job", "paymentType": "PT_TIMESHEET"},
            {"jobRefId": "NEW-1", "jobTitle": "Brand New Job", "paymentType": "PT_TIMESHEET"},
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "seen_jobs.json"
            state_path.write_text(
                json.dumps({"seen_ids": ["OLD-1"], "last_run_utc": None}),
                encoding="utf-8",
            )
            env = {
                "NSWS_REFRESH_TOKEN": "refresh",
                "TELEGRAM_BOT_TOKEN": "bot",
                "TELEGRAM_CHAT_ID": "chat",
                "STATE_PATH": str(state_path),
            }
            with patch.dict(os.environ, env, clear=True):
                rc = scraper.main()

            self.assertEqual(rc, 0)
            mock_send.assert_called_once()
            sent_text = mock_send.call_args[0][2]
            self.assertIn("1 new listing", sent_text)
            self.assertIn("NEW-1", sent_text)
            self.assertNotIn("OLD-1", sent_text)

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["seen_ids"], ["NEW-1", "OLD-1"])


if __name__ == "__main__":
    unittest.main()
