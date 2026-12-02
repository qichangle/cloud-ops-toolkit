"""Regression checks for queue isolation and credential exclusion."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from backup import FORMAT_V1, SQL, SQL_V2, copy_history, copy_traffic_records, inspect_db, job_result, reference
from snapshot_schema import ASSETS, project


class BackupTest(unittest.TestCase):
    def test_queued_and_running_jobs_only_enter_archive_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            preview = str(uuid4())
            launch = str(uuid4())
            credentials = {
                "token": "token_fixture_payload", "report_token": "report_fixture_payload",
                "lease": "lease_fixture_payload", "private_key": "private_fixture_payload",
                "push_endpoint": "https://example.com/private/push",
            }
            with closing(sqlite3.connect(root / "jobs.db")) as jobs, jobs:
                jobs.executescript("""
                    CREATE TABLE jobs (id TEXT, kind TEXT, status TEXT, created INTEGER, updated INTEGER,
                        expires INTEGER, attempts INTEGER, payload TEXT, result TEXT, lease TEXT, report_token TEXT);
                    CREATE TABLE job_events (seq INTEGER, id TEXT, at INTEGER, event TEXT, summary TEXT);
                    CREATE TABLE worker (last_seen INTEGER);
                    CREATE TABLE project_api_v1_jobs (job_id TEXT, project TEXT, bound_at INTEGER,
                        verified_at INTEGER, ssh_alias TEXT, reclaimed_at INTEGER);
                """)
                entries = [
                    ("launch-confirm", "running", {"previewId": preview, "provider": "colab", "planId": "g4"}),
                    ("launch-stop", "queued", {"launchId": launch, "provider": "colab", "planId": "g4"}),
                    ("future-operation", "created", {"opaque": credentials}),
                    ("launch-confirm", "cancelled", {"previewId": preview, "provider": "colab"}),
                ]
                for sequence, (kind, state, reference) in enumerate(entries):
                    identifier = str(uuid4())
                    jobs.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                        identifier, kind, state, 1, 2, 3, int(state != "cancelled"),
                        json.dumps({**reference, **credentials}),
                        json.dumps({"ok": False, "summary": credentials["private_key"]}),
                        credentials["lease"], credentials["report_token"],
                    ))
                    jobs.execute("INSERT INTO job_events VALUES (?,?,?,?,?)",
                                 (sequence, identifier, 2, "confirmed", credentials["push_endpoint"]))
                    if state == "running":
                        jobs.execute("INSERT INTO project_api_v1_jobs VALUES (?,?,?,?,?,?)",
                                     (identifier, "compute", 2, 3, "private-ssh-host.example.com", 4))
            with closing(sqlite3.connect(root / "manage.db")) as manage, manage:
                manage.executescript("""
                    CREATE TABLE maintenance (host TEXT, maintenance INTEGER, note TEXT, version INTEGER);
                    CREATE TABLE events (id INTEGER, at TEXT, action TEXT, host TEXT, summary TEXT);
                """)
                manage.execute("INSERT INTO maintenance VALUES ('host-1', 1, ?, 1)", (credentials["token"],))
            with closing(sqlite3.connect(":memory:")) as archive:
                archive.executescript(SQL + SQL_V2)
                copy_history(archive, root)
                data = archive.serialize()
                details = inspect_db(data)
                refs = dict(archive.execute("SELECT kind, reference_json FROM historical_jobs "
                                            "WHERE observed_status != 'cancelled'"))
                cancelled = archive.execute("SELECT reconciliation_required FROM historical_jobs "
                                            "WHERE observed_status = 'cancelled'").fetchone()
                owner = archive.execute("SELECT project,bound_at,verified_at,has_use_receipt,reclaimed_at "
                                        "FROM historical_project_ownership").fetchone()
            self.assertEqual(details["replayable_jobs"], 0)
            self.assertEqual(details["needs_reconciliation"], 3)
            self.assertEqual(details["job_status"], {"cancelled": 1, "queued": 1, "running": 1, "unclassified": 1})
            self.assertEqual(cancelled, (0,))
            self.assertEqual(details["coverage"], {"traffic_records": "database_absent", "project_ownership": "recorded"})
            self.assertEqual(owner, ("compute", 2, 3, 1, 4))
            self.assertNotIn(b"private-ssh-host.example.com", data)
            self.assertEqual(json.loads(refs["launch-confirm"])["previewId"], preview)
            self.assertEqual(json.loads(refs["launch-stop"])["launchId"], launch)
            self.assertEqual(json.loads(refs["unclassified"]), {})
            for marker in credentials.values():
                self.assertNotIn(marker.encode(), data)
            with closing(sqlite3.connect(root / "jobs.db")) as jobs:
                self.assertEqual(jobs.execute("SELECT count(*) FROM jobs WHERE lease IS NOT NULL").fetchone()[0], 4)

    def test_traffic_first_sample_then_versioned_history(self):
        with tempfile.TemporaryDirectory() as directory, closing(sqlite3.connect(":memory:")) as archive:
            path = Path(directory) / "traffic-records.db"
            path.touch()
            archive.executescript(SQL + SQL_V2)
            self.assertEqual(copy_traffic_records(archive, path), "table_absent")
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE traffic_records (account TEXT, version INTEGER, used TEXT, total TEXT, "
                           "observed TEXT, source TEXT)")
                db.executemany("INSERT INTO traffic_records VALUES (?,?,?,?,?,?)", [
                    ("standby", 0, "4.450", "1000", "2026-12-01T12:00:00Z", "private_source_fixture"),
                    ("standby", 1, "4.500001", "1000", "2026-12-01T13:00:00Z", "private_source_fixture"),
                ])
            self.assertEqual(copy_traffic_records(archive, path), "recorded")
            self.assertEqual(archive.execute("SELECT version,used,unit,source_kind FROM historical_traffic_records "
                                             "ORDER BY version").fetchall(),
                             [(0, "4.450", "GB", "baseline"), (1, "4.500001", "GB", "owner_registration")])
            self.assertNotIn(b"private_source_fixture", archive.serialize())

    def test_legacy_schema_keeps_original_receipt(self):
        with closing(sqlite3.connect(":memory:")) as legacy:
            legacy.executescript(SQL)
            report = inspect_db(legacy.serialize(), FORMAT_V1)
        self.assertNotIn("coverage", report)
        self.assertEqual(report["replayable_jobs"], 0)

    def test_release_handoff_keeps_status_and_excludes_private_guard(self):
        launch = str(uuid4())
        self.assertEqual(reference("release-preview", {"launchId": launch, "provider": "gcp",
                         "releaseTarget": {"privateIp": "10.0.0.4"}}),
                         {"launchId": launch, "provider": "gcp"})
        self.assertEqual(job_result("release-preview", {
            "ok": True, "releaseState": "disk_remaining", "releaseEligible": False,
            "releaseExpiresAt": "2026-12-01T13:00:00Z", "summary": "private artifact content",
            "releasePreview": {"guard": "secret_fixture", "address": "10.0.0.4"},
        }), {"ok": True, "releaseState": "disk_remaining", "releaseEligibleAtRecord": False,
              "releaseExpiresAt": "2026-12-01T13:00:00+00:00"})

    def test_snapshot_preserves_finance_and_filters_capabilities(self):
        source = {
            "accounts": [{
                "id": "gcp-main", "billing": "https://example.com/?credential=fixture",
                "apiKey": "fixture", "cloud": {"allowance": {
                    "balance": {"amount": 12.5, "currency": "USD", "accessToken": "fixture"}
                }}
            }],
            "hosts": [{"name": "https://example.com/?token=fixture"}],
            "pushSubscription": {"endpoint": "https://example.com/push"},
        }
        result = project(source, ASSETS)
        self.assertEqual(result["accounts"][0]["cloud"]["allowance"]["balance"],
                         {"amount": 12.5, "currency": "USD"})
        self.assertIsNone(result["hosts"][0]["name"])
        self.assertNotIn("fixture", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
