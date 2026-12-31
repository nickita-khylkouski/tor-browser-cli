import unittest
import tempfile
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from tor_browser_cli.browser import TorBrowserController
from tor_browser_cli.challenge import run_challenge
from tor_browser_cli.cli import build_parser, main


class FakeChallengeController:
    def __init__(self):
        self.calls = []

    def eval_js(self, expression):
        self.calls.append(expression)
        if "No supported challenge structure" in expression:
            return {"result": {"mode": "six", "input_selector": "input[maxlength=\"1\"]", "region": [2, 3, 40, 40]}}
        if ".length" in expression:
            return {"result": 6}
        return {"result": None}

    def _drv(self):
        return type("Driver", (), {"current_url": "https://example.onion/login"})()


class FeatureTests(unittest.TestCase):
    def test_controller_initializes_event_state(self):
        with tempfile.TemporaryDirectory() as folder:
            ctrl = TorBrowserController(session_dir=Path(folder))
            self.assertIsNotNone(ctrl._ev_lock)
            self.assertEqual(ctrl._dialog_log, [])

    def test_six_challenge_uses_one_model_call(self):
        ctrl = FakeChallengeController()
        with patch("tor_browser_cli.challenge._image", return_value=Image.new("RGB", (40, 40))), \
             patch("tor_browser_cli.challenge._answer", return_value="ABC123") as answer, \
             patch("tor_browser_cli.challenge.time.sleep"):
            result = run_challenge(ctrl, action="solve", mode="auto")
        self.assertTrue(result["ok"])
        self.assertEqual(result["answer"], "ABC123")
        answer.assert_called_once()
        self.assertEqual(sum(".focus()" in call for call in ctrl.calls), 6)

    def test_site_block_detection_is_explicit(self):
        ctrl = TorBrowserController.__new__(TorBrowserController)
        ctrl._site_config = {"example.onion": {"block_title": ["Access Queue"], "block_text": ["try later"]}}
        self.assertTrue(ctrl._health("https://example.onion/", "Access Queue")["blocked"])
        self.assertTrue(ctrl._health("https://example.onion/", "Home", "Try later")["blocked"])
        self.assertFalse(ctrl._health("https://other.onion/", "Access Queue")["blocked"])

    def test_new_cli_arguments_parse(self):
        parser = build_parser()
        args = parser.parse_args(["--json", "--pace", "1.5", "snapshot", "--structured"])
        self.assertTrue(args.structured)
        self.assertEqual(args.pace, 1.5)
        args = parser.parse_args(["challenge", "detect", "--region", "1", "2", "3", "4"])
        self.assertEqual(args.region, [1, 2, 3, 4])

    def test_fetch_session_reaches_daemon(self):
        sent = []
        with patch.object(sys, "argv", ["tor-browser", "fetch", "--session", "https://example.onion/"]), \
             patch("tor_browser_cli.cli._ensure_daemon", return_value=Path("/tmp/fake.sock")), \
             patch("tor_browser_cli.cli._send_raw", side_effect=lambda sock, payload, timeout: sent.append(payload) or {"ok": True}), \
             redirect_stdout(io.StringIO()):
            main()
        self.assertTrue(sent[0]["browser_session"])

    def test_cookie_file_is_private_and_origin_checked(self):
        ctrl = TorBrowserController.__new__(TorBrowserController)
        driver = type("Driver", (), {"current_url": "https://example.onion/list",
                                     "get_cookies": lambda self: [{"name": "sid", "value": "abc", "domain": "example.onion"}],
                                     "add_cookie": lambda self, cookie: None})()
        ctrl._drv = lambda: driver
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "cookies.json"
            ctrl.cookies("save", str(path))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            driver.current_url = "https://other.onion/"
            with self.assertRaisesRegex(ValueError, "origin"):
                ctrl.cookies("restore", str(path))

    def test_session_fetch_rejects_other_origin(self):
        ctrl = TorBrowserController.__new__(TorBrowserController)
        ctrl.start_tor = lambda: None
        ctrl._pace_navigation = lambda: None
        ctrl._drv = lambda: type("Driver", (), {"current_url": "https://example.onion/"})()
        with self.assertRaisesRegex(ValueError, "current browser origin"):
            ctrl.fetch(browser_session=True, url="https://other.onion/")

    def test_eval_retry_requires_explicit_safe_flag(self):
        ctrl = TorBrowserController.__new__(TorBrowserController)
        ctrl._check_dialog_gate = lambda: None
        calls = []

        def call(expression):
            calls.append(expression)
            if len(calls) == 1:
                raise RuntimeError("Browser script error: SyntaxError")
            return {"result": {"type": "string", "value": "42"}}

        ctrl._call_fn = call
        self.assertEqual(ctrl.eval_js("document.title", retry_safe=True)["result"], 42)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
