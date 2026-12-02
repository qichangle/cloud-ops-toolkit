from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import ai_usage


class Capture(io.BytesIO):
    def close(self):
        self.messages = [json.loads(line) for line in self.getvalue().splitlines()]
        super().close()


class AiUsageTests(unittest.TestCase):
    def test_codex_bucket_only_and_privacy_projection(self):
        weekly = {"windowDurationMins": 10080, "usedPercent": 0, "resetsAt": 1730947200,
                  "email": "private@example.invalid", "accountId": "private-id"}
        result = {"rateLimits": {"primary": weekly},
                  "rateLimitsByLimitId": {"codex": {"primary": weekly, "secondary": None},
                                          "other": {"primary": weekly}}}
        self.assertEqual(ai_usage._codex_windows(result), [
            {"durationMinutes": 10080, "usedPercent": 0, "resetsAt": "2024-11-07T02:40:00+00:00"},
        ])
        del result["rateLimitsByLimitId"]["codex"]
        self.assertEqual(ai_usage._codex_windows(result), [])

    def test_legacy_partial_window_and_invalid_fields(self):
        windows = ai_usage._codex_windows({"rateLimits": {
            "primary": {"windowDurationMins": 300, "usedPercent": float("nan"), "resetsAt": 10**30},
            "secondary": {"usedPercent": True},
        }})
        self.assertEqual(windows, [{"durationMinutes": 300, "usedPercent": None, "resetsAt": None}])

    def test_exchange_only_requests_subscription_limits(self):
        for kind in ("chatgpt", "apiKey"):
            with self.subTest(kind=kind):
                replies = [
                    {"id": 1, "result": {"userAgent": "sample"}},
                    {"method": "account/updated", "params": {"authMode": kind}},
                    {"id": 2, "result": {"account": {"type": kind, "email": "private@example.invalid"}}},
                    {"id": 3, "result": {"rateLimits": {"primary": {"usedPercent": 10}}}},
                ]
                process = SimpleNamespace(stdin=Capture(), stdout=io.BytesIO(
                    b"\n".join(json.dumps(reply).encode() for reply in replies) + b"\n"))
                outcome = {}
                ai_usage._exchange(process, outcome)
                messages = process.stdin.messages
                self.assertEqual(messages[2], {"method": "account/read", "id": 2,
                                               "params": {"refreshToken": False}})
                methods = ["initialize", "initialized", "account/read"]
                if kind == "chatgpt":
                    methods.append("account/rateLimits/read")
                    self.assertEqual(outcome["windows"][0]["usedPercent"], 10)
                else:
                    self.assertTrue(outcome["subscription_absent"])
                self.assertEqual([item["method"] for item in messages], methods)
                self.assertNotIn("private@example.invalid", json.dumps(outcome))

    def test_opt_in_and_proxy_fallback(self):
        with patch.dict(ai_usage.os.environ, {}, clear=True), patch.object(ai_usage, "_attempt") as run:
            self.assertEqual(ai_usage.collect_ai_usage()["status"], "disabled")
            run.assert_not_called()
        with tempfile.TemporaryDirectory() as temp:
            cli = Path(temp) / "codex.exe"
            cli.touch()
            window = {"durationMinutes": 300, "usedPercent": 25, "resetsAt": None}
            with patch.object(ai_usage, "_attempt", side_effect=[
                {"disconnected": True}, {"windows": [window]},
            ]) as run:
                self.assertEqual(ai_usage.collect_ai_usage(executable=cli)["subscription"],
                                 {"windows": [window]})
                first, second = (call.args for call in run.call_args_list)
                self.assertEqual(first[1], ["proxy"])
                self.assertEqual(second[1][:2], ["--listen", "stdio://"])
                self.assertEqual(first[2], second[2])
            with patch.object(ai_usage, "_attempt", return_value={
                "initialized": True, "disconnected": True,
            }) as run:
                self.assertEqual(ai_usage.collect_ai_usage(executable=cli)["status"], "unavailable")
                run.assert_called_once()

    def test_timeout_reaps_the_process_it_started(self):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            with patch.object(ai_usage.subprocess, "Popen", return_value=process):
                self.assertEqual(ai_usage._attempt(Path(sys.executable), [], time.monotonic() + 0.1), {})
            self.assertIsNotNone(process.poll())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    def test_stale_snapshot_preserves_observation_and_strips_unknown_fields(self):
        now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
        previous = {"source": "codex_app_server", "status": "available",
                    "observedAt": "2026-12-01T11:00:00Z", "path": "private",
                    "subscription": {"windows": [{"durationMinutes": 300, "usedPercent": 70,
                                                   "resetsAt": "private", "email": "private"}]}}
        stale = ai_usage._previous_snapshot(previous, now)
        self.assertEqual(stale, {
            "status": "stale", "source": "codex_app_server", "observedAt": "2026-12-01T11:00:00+00:00",
            "subscription": {"windows": [{"durationMinutes": 300, "usedPercent": 70, "resetsAt": None}]},
        })
        self.assertEqual(ai_usage._previous_snapshot(stale, now + timedelta(days=1))["status"],
                         "unavailable")


if __name__ == "__main__":
    unittest.main()
