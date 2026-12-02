"""Run against the Colab CLI's response schemas without network or credentials."""

from collections import deque
from contextlib import nullcontext
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from colab_cli.client import COLAB_XSRF_TOKEN_HEADER, Client, Prod
from colab_cli.state import StateStore
from requests import Response
from requests.exceptions import ConnectionError, ReadTimeout

import colab_provision as adapter


ENDPOINT = "private-test-endpoint"
OTHER = "other-test-endpoint"
TICKET = "private-test-ticket"
ACCOUNT = "private-test-account"
PRIVATE_BODY = "private-test-response-body"
PROXY = {"token": "private-test-runtime-token", "url": "https://example.invalid",
         "tokenExpiresInSeconds": 60}


def response_body(endpoint=ENDPOINT, **fields):
    return {"endpoint": endpoint, "runtimeProxyInfo": PROXY, **fields}


def listed(endpoint=ENDPOINT, accelerator="T4"):
    return response_body(endpoint, accelerator=accelerator, variant=1, machineShape=0)


class LocalTransport:
    def __init__(self, test):
        self.test = test
        self.steps = deque()
        self.requests = []
        self.assign_notebook = None

    def request(self, method, url, **kwargs):
        parts = urlsplit(url)
        self.requests.append((method, parts.path))
        operation = (method, parts.path)
        self.test.assertTrue(self.steps, f"Unexpected request {operation}")
        expected, payload = self.steps.popleft()
        self.test.assertEqual(operation, expected)
        self.test.assertEqual(kwargs["allow_redirects"], False)
        timeout = adapter.ASSIGN_TIMEOUT if operation == ("POST", "/tun/m/assign") else adapter.READ_TIMEOUT
        self.test.assertEqual(kwargs["timeout"], timeout)
        if parts.path == "/tun/m/assign":
            notebook = parse_qs(parts.query)["nbh"][0]
            if method == "GET" and not self.assign_notebook:
                self.assign_notebook = notebook
            self.test.assertEqual(notebook, self.assign_notebook)
            if method == "POST":
                self.test.assertEqual(kwargs["headers"][COLAB_XSRF_TOKEN_HEADER["key"]], TICKET)
        if payload == "ticket":
            payload = {"nbh": parse_qs(parts.query)["nbh"][0], "acc": "T4",
                       "token": TICKET, "variant": "GPU"}
        if isinstance(payload, Exception):
            raise payload
        status, body = payload if isinstance(payload, tuple) else (200, payload)
        response = Response()
        response.status_code = status
        response.request = type("Request", (), {"headers": {}})()
        response._content = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        return response


class ColabProvisionTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(temporary)
        self.store = StateStore(str(self.directory / "sessions.json"))
        self.transport = LocalTransport(self)
        self.expected = []
        self.client = Client(Prod(), self.transport)
        adapter._bound_requests(self.transport)
        self.job = str(uuid4())
        self.name = "cloudops-" + self.job.replace("-", "")
        self.enterContext(patch.object(adapter, "_state_directory", return_value=self.directory))
        self.enterContext(patch("colab_cli.state.StateStore", return_value=self.store))
        self.enterContext(patch.object(adapter, "_client", side_effect=lambda: nullcontext((self.client, ACCOUNT))))
        self.sleep = self.enterContext(patch.object(adapter.time, "sleep"))
        self.enterContext(patch.dict("os.environ", {"COLAB_CLI_REQUEST_TIMEOUT": "99"}))

    def step(self, method, path, payload):
        operation = (method, "/tun/m/" + path)
        self.expected.append(operation)
        self.transport.steps.append((operation, payload))

    def submit(self, payload):
        self.step("GET", "ccu-info", {"currentBalance": 3, "eligibleGpus": ["T4"]})
        self.step("GET", "assign", "ticket")
        self.step("POST", "assign", payload)

    def execute(self, action="launch", model="t4"):
        self.transport.assign_notebook = None
        result = adapter._dispatch(action, [model, self.job])
        self.assertFalse(self.transport.steps)
        self.assertEqual(self.transport.requests, self.expected)
        for private in (ENDPOINT, OTHER, TICKET, ACCOUNT, PRIVATE_BODY, PROXY["token"], PROXY["url"]):
            self.assertNotIn(private, result["summary"])
        return result

    def record(self):
        with adapter._ledger() as db:
            return db.execute("SELECT * FROM launches WHERE job_id=?", (self.job,)).fetchone()

    def add_old_record(self, state, endpoint=None, account=ACCOUNT):
        with adapter._ledger() as db:
            db.execute("INSERT INTO launches VALUES (?, 't4', ?, ?, ?, ?)",
                       (self.job, account, str(uuid4()), state, endpoint))
            db.commit()

    def test_429_is_explicit_refusal_without_extra_requests(self):
        self.submit((429, PRIVATE_BODY))
        result = self.execute()
        self.assertFalse(result["ok"])
        self.assertIn("拒绝了申请（HTTP 429）", result["summary"])
        self.assertEqual(self.record()["state"], "rejected")
        self.assertFalse(self.execute()["ok"])
        self.assertFalse(self.execute("stop")["ok"])
        self.sleep.assert_not_called()

    def test_503_or_transport_failure_retains_cause_after_empty_readback(self):
        for failure, label in (
            ((503, PRIVATE_BODY), "HTTP 503"),
            (ReadTimeout(PRIVATE_BODY), "传输超时"),
            (ConnectionError(PRIVATE_BODY), "网络传输错误"),
            ((418, PRIVATE_BODY), "HTTP 错误"),
            (PRIVATE_BODY, "响应解码或格式校验失败"),
            ({"endpoint": ENDPOINT}, "响应解码或格式校验失败"),
            ("", "响应解码或格式校验失败"),
        ):
            with self.subTest(label=label):
                self.job = str(uuid4())
                self.submit(failure)
                for _ in adapter.READBACK_DELAYS:
                    self.step("GET", "assign", "ticket")
                result = self.execute()
                self.assertFalse(result["ok"])
                self.assertIn(label, result["summary"])
                self.assertIn("未查到", result["summary"])
                self.assertNotIn("418", result["summary"])
                self.assertEqual(self.record()["state"], "pending")

    def test_slow_visibility_requires_both_reads_after_a_successful_post(self):
        self.submit(response_body(accelerator="T4", variant=1))
        self.step("GET", "assign", "ticket")
        self.step("GET", "assignments", {"assignments": []})
        self.step("GET", "assign", response_body())
        self.step("GET", "assignments", {"assignments": [listed(OTHER)]})
        self.step("GET", "assign", response_body())
        self.step("GET", "assignments", {"assignments": [listed(OTHER), listed()]})
        result = self.execute()
        self.assertTrue(result["ok"])
        self.assertIn(self.name, result["summary"])
        self.assertEqual(self.record()["state"], "active")
        self.assertEqual(self.record()["endpoint"], ENDPOINT)
        self.assertTrue(adapter._change_cli_session(self.name))
        self.assertEqual([call.args for call in self.sleep.call_args_list], [(1,), (3,)])

    def test_timeout_recovers_when_readback_appears(self):
        self.submit(ReadTimeout(PRIVATE_BODY))
        self.step("GET", "assign", ConnectionError(PRIVATE_BODY))
        self.step("GET", "assign", response_body())
        self.step("GET", "assignments", {"assignments": [listed()]})
        result = self.execute()
        self.assertTrue(result["ok"])
        self.assertIn("传输超时", result["summary"])

    def test_readback_error_is_distinct_from_absence(self):
        self.submit((503, PRIVATE_BODY))
        for _ in adapter.READBACK_DELAYS:
            self.step("GET", "assign", (502, PRIVATE_BODY))
        result = self.execute()
        self.assertFalse(result["ok"])
        self.assertIn("HTTP 503", result["summary"])
        self.assertIn("回查失败（HTTP 502）", result["summary"])
        self.assertNotIn("未查到", result["summary"])

    def test_ticket_query_failure_cannot_submit_or_create_a_record(self):
        self.step("GET", "ccu-info", {"currentBalance": 3, "eligibleGpus": ["T4"]})
        self.step("GET", "assign", (503, PRIVATE_BODY))
        result = self.execute()
        self.assertFalse(result["ok"])
        self.assertIn("分配许可查询失败（HTTP 503）", result["summary"])
        self.assertIsNone(self.record())

    def test_old_pending_row_is_reconciled_then_only_its_runtime_is_released(self):
        self.add_old_record("pending")
        self.step("GET", "assign", response_body())
        self.step("GET", "assignments", {"assignments": [listed()]})
        self.assertTrue(self.execute()["ok"])
        self.assertTrue(adapter._change_cli_session(self.name))
        self.step("GET", "assign", response_body())
        self.step("GET", "assignments", {"assignments": [listed(), listed(OTHER)]})
        self.step("GET", f"unassign/{ENDPOINT}", {"token": TICKET})
        self.step("POST", f"unassign/{ENDPOINT}", "")
        self.step("GET", "assign", "ticket")
        self.step("GET", "assignments", {"assignments": [listed(OTHER)]})
        self.assertTrue(self.execute("stop")["ok"])
        self.assertEqual(self.record()["state"], "released")
        self.assertFalse(adapter._change_cli_session(self.name))
        self.assertTrue(self.execute("stop")["ok"])

    def test_stop_rejects_changed_endpoint_or_wrong_hardware(self):
        self.add_old_record("active", ENDPOINT)
        self.step("GET", "assign", response_body(OTHER))
        self.assertFalse(self.execute("stop")["ok"])
        self.step("GET", "assign", response_body())
        self.step("GET", "assignments", {"assignments": [listed(accelerator="L4")]})
        self.assertFalse(self.execute("stop")["ok"])
        self.assertFalse(self.execute("stop", "l4")["ok"])
        self.assertEqual(self.record()["state"], "active")

    def test_stop_rejects_wrong_oauth_identity(self):
        self.add_old_record("active", ENDPOINT, account="different-account")
        self.assertFalse(self.execute("stop")["ok"])

    def test_pending_endpoint_is_kept_when_neither_read_shows_it(self):
        self.submit(response_body(accelerator="T4", variant=1))
        for _ in adapter.READBACK_DELAYS:
            self.step("GET", "assign", "ticket")
            self.step("GET", "assignments", {"assignments": []})
        self.assertFalse(self.execute()["ok"])
        self.assertEqual((self.record()["state"], self.record()["endpoint"]), ("pending", ENDPOINT))
        self.step("GET", "assign", "ticket")
        self.step("GET", "assignments", {"assignments": [listed(OTHER)]})
        self.assertFalse(self.execute("stop")["ok"])
        self.assertEqual(self.record()["state"], "pending")

    def test_old_releasing_row_only_reads_back(self):
        self.add_old_record("releasing", ENDPOINT)
        self.step("GET", "assign", response_body())
        self.step("GET", "assignments", {"assignments": [listed()]})
        self.assertFalse(self.execute("stop")["ok"])
        self.step("GET", "assign", "ticket")
        self.step("GET", "assignments", {"assignments": []})
        self.assertTrue(self.execute("stop")["ok"])
        self.assertEqual(self.record()["state"], "released")

    def test_subprocess_deadline_has_a_distinct_safe_summary(self):
        timeout = subprocess.TimeoutExpired(TICKET, adapter.OPERATION_TIMEOUT, output=PRIVATE_BODY)
        with patch.object(adapter.subprocess, "run", side_effect=timeout) as run:
            result = adapter._invoke("launch", "t4", self.job)
            self.assertEqual(run.call_args.kwargs["timeout"], adapter.OPERATION_TIMEOUT)
        self.assertFalse(result["ok"])
        self.assertIn("本地等待上限", result["summary"])
        self.assertNotIn(TICKET, result["summary"])
        self.assertNotIn(PRIVATE_BODY, result["summary"])


if __name__ == "__main__":
    unittest.main()
