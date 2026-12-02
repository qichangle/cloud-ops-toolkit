import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Event
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

if sys.platform == "win32":
    sys.modules.setdefault("fcntl", SimpleNamespace())

import google_colab_a1 as worker


JOB_ID = "00000000-0000-4000-8000-000000000001"


def lease(provider):
    return {"ok": True, "lease": "1" * 64, "leaseUntil": "2099-01-01T00:00:00+00:00",
            "job": {"id": JOB_ID, "status": "running", "executor": provider,
                    "kind": "refresh-colab" if provider == "colab" else "gcp-start"}}


class StopWorker(Exception):
    pass


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.marker = "first"
        self.clock = SimpleNamespace(monotonic=lambda: self.t, time=time.time)
        self.t = 0
        self.addCleanup(patch.stopall)
        patch.object(worker, "_activation", side_effect=lambda _: self.marker).start()
        patch.object(worker, "time", self.clock).start()
        self.check = patch.object(worker, "_authorization", return_value="ready").start()
        self.exchange = patch.object(worker, "exchange", return_value={"ok": True}).start()
        self.grant = worker.Authorization("google", self.marker)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.pending = Path(directory.name) / "pending.json"

    def test_first_check_and_hard_expiry(self):
        worker.cycle("google", self.pending, self.grant)
        self.exchange.assert_not_called()

        def slow_check(_):
            self.t = 48
            return "ready"

        self.check.side_effect = slow_check
        self.grant.refresh()
        self.assertTrue(self.grant.ready())
        self.exchange.reset_mock()
        self.t = 119
        worker.cycle("google", self.pending, self.grant)
        self.t = 120
        self.clock.time = lambda: -1000000
        worker.cycle("google", self.pending, self.grant)
        self.exchange.assert_called_once_with("google", {"action": "poll"})

    def test_revoked_before_broker_receives_heartbeat(self):
        self.grant.refresh()
        self.check.return_value = "authorization-required"

        def reject(_provider, message):
            self.assertFalse(self.grant.ready())
            self.assertEqual(message["authorization"], "authorization-required")
            raise TimeoutError

        self.exchange.side_effect = reject
        self.grant.refresh()
        self.assertFalse(self.grant.ready())

    def test_old_check_never_publishes_for_new_marker(self):
        def replaced(_):
            self.marker = "second"
            return "ready"

        self.check.side_effect = replaced
        self.grant.refresh()
        self.exchange.assert_not_called()
        self.assertFalse(self.grant.ready())
        self.assertFalse(worker.Authorization("google", "second").ready())

    def test_expired_check_and_unacknowledged_check_cannot_grant(self):
        def expired(_):
            self.t = 120
            return "ready"

        self.check.side_effect = expired
        self.grant.refresh()
        self.exchange.assert_not_called()
        self.assertFalse(self.grant.ready())
        self.check.side_effect = None
        self.exchange.return_value = {"ok": False}
        self.grant.refresh()
        self.assertFalse(self.grant.ready())

    def test_single_flight_across_marker_replacement(self):
        started = Event()
        complete = Event()
        calls = []
        self.exchange.side_effect = lambda _, msg: calls.append(msg) or {"ok": True}

        def blocked(_):
            started.set()
            if not complete.wait(5):
                raise AssertionError("test did not release the check")
            return "ready"

        def tick(_):
            self.assertTrue(started.wait(5))
            self.marker = "second"
            self.t += 60
            if self.t < 180:
                return
            complete.set()
            raise StopWorker

        self.addCleanup(complete.set)
        self.clock.sleep = tick
        self.check.side_effect = blocked
        with patch.dict(os.environ, STATE_DIRECTORY=str(self.pending.parent)), self.assertRaises(StopWorker):
            worker.worker("google")
        self.check.assert_called_once_with("google")
        self.assertEqual(calls, [])

    def test_first_finish_follows_durable_write_and_retry_precedes_poll(self):
        self.grant.refresh()
        report = {"ok": True, "summary": "done"}

        def send(_provider, message):
            if message["action"] == "poll":
                return lease("google")
            self.assertEqual(self.pending.read_bytes(), worker._dump(message))
            if self.marker == "first":
                raise TimeoutError
            return {"ok": False, "error": "lease_closed"}

        self.exchange.side_effect = send
        save = worker._save if sys.platform != "win32" else lambda path, data, _: path.write_bytes(worker._dump(data))
        with patch.object(worker, "_run", return_value=report) as run, patch.object(worker, "_save", side_effect=save):
            with self.assertRaises(TimeoutError):
                worker.cycle("google", self.pending, self.grant)
            self.assertTrue(self.pending.exists())
            self.marker = None
            worker.cycle("google", self.pending, None)
        run.assert_called_once()
        self.assertFalse(self.pending.exists())
        self.assertEqual([call.args[1]["action"] for call in self.exchange.call_args_list],
                         ["heartbeat", "poll", "finish", "finish"])

    def test_failed_write_prevents_immediate_finish(self):
        self.grant.refresh()
        self.exchange.return_value = lease("google")
        with patch.object(worker, "_run", return_value={"ok": True, "summary": "done"}), \
                patch.object(worker, "_save", side_effect=OSError("disk write failed")), self.assertRaises(OSError):
            worker.cycle("google", self.pending, self.grant)
        self.assertEqual([call.args[1]["action"] for call in self.exchange.call_args_list], ["heartbeat", "poll"])

    def test_expiry_during_poll_does_not_execute(self):
        self.grant.refresh()
        reports = []

        def send(_provider, message):
            if message["action"] == "poll":
                self.t = 120
                return lease("google")
            reports.append(message)
            return {"ok": True}

        self.exchange.side_effect = send
        with patch.object(worker, "_run") as run, \
                patch.object(worker, "_save", side_effect=lambda path, data, _: path.write_bytes(worker._dump(data))):
            worker.cycle("google", self.pending, self.grant)
        run.assert_not_called()
        self.assertIs(reports[0]["retryable"], True)


def latency(module, provider):
    """Run the actual loop against a one-job queue and a six-second second check."""
    offset = 0
    arrival = claimed = completed = finished = None
    checks = 0

    def check(_):
        nonlocal checks, arrival
        checks += 1
        if checks == 2:
            arrival = time.monotonic() + 0.1
            time.sleep(6)
        return "ready"

    def exchange(_, message):
        nonlocal offset, claimed, finished
        if message["action"] == "poll":
            offset = 45  # Skip the idle interval before the refresh.
            if arrival is not None and time.monotonic() >= arrival:
                claimed = time.monotonic()
                return lease(provider)
            return {"ok": True, "job": None}
        if message["action"] == "finish":
            finished = time.monotonic()
        return {"ok": True}

    def run(*_):
        nonlocal completed
        completed = time.monotonic()
        return {"ok": True, "summary": "simulation"}

    started = time.monotonic()

    def sleep(seconds):
        if finished is not None:
            raise StopWorker
        if time.monotonic() - started > 20:
            raise TimeoutError("simulated job never finished")
        time.sleep(seconds)

    clock = SimpleNamespace(time=time.time, monotonic=lambda: time.monotonic() + offset, sleep=sleep)
    with tempfile.TemporaryDirectory() as state, patch.dict(os.environ, STATE_DIRECTORY=state), \
            patch.multiple(module, time=clock, exchange=exchange, _run=run, _authorization=check, \
                           _activation=lambda _: "active", \
                           _save=lambda path, data, _: path.write_bytes(module._dump(data))):
        try:
            module.main(provider, "--worker")
        except StopWorker:
            pass
    return {"queuedSeconds": round(claimed - arrival, 3), "finishSeconds": round(finished - completed, 3)}


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--compare":
        baseline = ModuleType("baseline")
        baseline.__file__ = worker.__file__
        source = sys.stdin.buffer.read() if sys.argv[2] == "-" else Path(sys.argv[2]).read_bytes()
        exec(compile(source, "baseline", "exec"), vars(baseline))
        for provider in ("google", "colab"):
            print(json.dumps({"provider": provider, "before": latency(baseline, provider),
                              "after": latency(worker, provider)}), flush=True)
    else:
        unittest.main()
