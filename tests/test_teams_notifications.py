"""No real webhooks or database connections are used in these tests."""

import json
import unittest
from urllib.error import HTTPError
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from types import SimpleNamespace

import teams_notifications as teams


class NotificationTests(unittest.TestCase):
    def test_http_status_is_logged_without_url_or_response(self):
        with TemporaryDirectory() as folder, patch.object(teams, "send", side_effect=HTTPError("https://secret", 401, "private response", {}, None)):
            with self.assertLogs("nppes.monthly", level="WARNING") as logs:
                teams.notify(Path(folder), "test:http", "Warning", "Test")
            self.assertIn("HTTP 401", str(logs.output))
            self.assertNotIn("secret", str(logs.output))
            self.assertNotIn("private response", str(logs.output))

    def test_explicit_test_mode_never_dispatches_import_or_readiness(self):
        from run_monthly_nppes import main
        for accepted in (True, False):
            with TemporaryDirectory() as folder, patch("sys.argv", ["runner", "--work-dir", folder, "--test-notification"]), patch("run_monthly_nppes.notify", return_value=accepted) as notice, patch("run_monthly_nppes.run") as run, patch("run_monthly_nppes.check_readiness") as readiness, patch("run_monthly_nppes.logging.FileHandler"), patch("run_monthly_nppes.logging.basicConfig"):
                self.assertEqual(main(), 0 if accepted else 1)
                run.assert_not_called()
                readiness.assert_not_called()
                self.assertIn("test:", notice.call_args.args[1])

    def test_monthly_success_only_after_processing_returns(self):
        from run_monthly_nppes import run
        for failure in (False, True):
            with self.subTest(failure=failure), TemporaryDirectory() as folder:
                work = Path(folder)
                name = "NPPES_Data_Dissemination_December_2026_V2.zip"
                (work / "archives").mkdir()
                (work / "archives" / name).touch()
                state = work / "state.json"
                state.write_text(json.dumps({"period": "2026-12", "status": "ready", "url": "https://download.cms.gov/nppes/" + name}))
                args = SimpleNamespace(work_dir=work, include_weekly=False, resume=False)
                pyodbc = MagicMock()
                pyodbc.connect.return_value.cursor.return_value.execute.return_value.fetchone.side_effect = [None, ("November_2026",)]
                with patch.dict("sys.modules", {"pyodbc": pyodbc}), patch("run_monthly_nppes.sql_settings", return_value="settings"), patch("run_monthly_nppes.is_valid_archive", return_value=True), patch("run_monthly_nppes.notify") as notify, patch("run_monthly_nppes.process_release", side_effect=ValueError("bad") if failure else None, return_value=12):
                    self.assertEqual(run(args, state, lambda: datetime(2026, 12, 16)), int(failure))
                    if failure:
                        notify.assert_not_called()
                    else:
                        self.assertEqual(notify.call_args.args[2], "Success")
                        self.assertIn("12", notify.call_args.args[3])

    def test_payload_and_deduplication(self):
        with TemporaryDirectory() as folder, patch.object(teams, "send") as send:
            path = Path(folder)
            for _ in range(2):
                teams.notify(path, "committed:test.zip", "Success", "Committed 12 rows")
            send.assert_called_once()
            card = send.call_args.args[0]
            self.assertEqual(card["type"], "message")
            body = card["attachments"][0]["content"]["body"]
            self.assertEqual(body[-1]["text"], "Committed 12 rows")
            self.assertIn("Timestamp (UTC)", str(body))

    def test_pending_retries_without_losing_event_or_leaking_secret(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            with patch.object(teams, "send", side_effect=RuntimeError("SECRET_URL")):
                with self.assertLogs("nppes.monthly", level="WARNING") as logs:
                    teams.notify(path, "failure:today", "Failure", "Review the log")
                self.assertNotIn("SECRET_URL", str(logs.output))
            with patch.object(teams, "send") as send:
                teams.flush(path)
                teams.flush(path)
                send.assert_called_once()

    def test_missing_or_unapproved_endpoint_never_sends(self):
        for url in ("", "http://example.com", "https://example.com/secret",
                    "https://evil.environment.api.powerplatform.com:444/secret"):
            with patch.dict("os.environ", {"NPPES_TEAMS_WEBHOOK": url}), patch.object(teams, "build_opener") as opener:
                with self.assertRaises(ValueError):
                    teams.send({})
                opener.assert_not_called()

    def test_https_card_and_timeout(self):
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.status = 202
        with patch.dict("os.environ", {"NPPES_TEAMS_WEBHOOK": "https://test.environment.api.powerplatform.com/path?sig=secret"}), patch.object(teams, "build_opener", return_value=opener):
            teams.send({"type": "message"})
        args, kwargs = opener.open.call_args
        self.assertEqual(kwargs["timeout"], 30)
        self.assertEqual(json.loads(args[0].data), {"type": "message"})

    def test_redirects_are_not_followed(self):
        self.assertIsNone(teams.NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example"))

    def test_queue_failure_does_not_raise_into_import(self):
        with patch.object(teams, "connect", side_effect=OSError("private")):
            with self.assertLogs("nppes.monthly", level="ERROR"):
                teams.notify(Path("unused"), "id", "Success", "Committed")


if __name__ == "__main__":
    unittest.main()
