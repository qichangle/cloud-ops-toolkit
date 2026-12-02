from contextlib import closing
import json
import os
from pathlib import Path
import runpy
import sqlite3
import unittest
from unittest.mock import patch
from uuid import uuid4

import device
import device_access as access
import jobs
import test_portal


class DeviceAccessTest(unittest.TestCase):
    call = test_portal.PortalTest.call

    def setUp(self):
        test_portal.PortalTest.setUp(self)
        self.policy = self.root / 'access.json'
        self.enterContext(patch.object(access, 'POLICY', self.policy))
        self.enterContext(patch.object(jobs, 'DB', str(self.root / 'jobs.db')))
        jobs.initialize()
        self.identifier = 'a' * 32
        with closing(sqlite3.connect(device.DB)) as db, db:
            db.execute('INSERT INTO phones VALUES (?, ?, ?, ?)',
                       (self.identifier, device.digest(self.phone), 'fixture', 1))

    def grants(self, *rules):
        self.policy.write_text(json.dumps({'version': 1, 'default': 'owner', 'phones': {self.identifier: list(rules)}}))

    def test_permission_change_applies_to_same_session(self):
        body = {'action': 'create', 'requestId': str(uuid4()), 'item': {'title': 'fixture'}}
        self.grants()
        self.assertFalse(self.call('subscriptions', session=self.phone)[1]['writable'])
        self.assertEqual(403, self.call('subscriptions', body, self.phone)[0])
        self.grants('subscriptions.edit')
        self.assertTrue(self.call('subscriptions', session=self.phone)[1]['writable'])
        self.assertEqual(200, self.call('subscriptions', body, self.phone)[0])
        self.assertEqual(403, self.call('interests', body, self.phone)[0])
        self.assertTrue(self.call('interests', session=self.desktop)[1]['writable'])

    def test_broken_or_missing_required_policy_fails_closed(self):
        self.policy.write_text('{}')
        self.assertTrue(self.call('subscriptions', session=self.desktop)[1]['writable'])
        self.assertEqual(503, self.call('subscriptions', session=self.phone)[0])
        self.policy.unlink()
        with patch.dict(os.environ, {'CLOUDOPS_REQUIRE_PHONE_POLICY': '1'}):
            self.assertEqual(503, self.call('subscriptions', session=self.phone)[0])
        self.assertEqual(200, self.call('subscriptions', read_auth=True)[0])

    def fixture_job(self, kind, provider):
        job_id = str(uuid4())
        with closing(jobs.connect()) as db, db:
            db.execute("INSERT INTO jobs(id,kind,payload,status,created,updated,expires,available) "
                       "VALUES(?,?,?,'succeeded',1,1,2,1)", (job_id, kind, json.dumps({'provider': provider})))
        return job_id

    def authorized_job(self, allowed, grants, **body):
        payload = {'requestId': str(uuid4()), **body}
        if allowed:
            access.require_job(frozenset(grants), payload, jobs)
        else:
            with self.assertRaises(jobs.RequestError) as error:
                access.require_job(frozenset(grants), payload, jobs)
            self.assertEqual(403, error.exception.status)

    def test_creation_is_bound_to_preview_provider_and_plan(self):
        key = self.fixture_job(jobs.LAUNCH_PREVIEW, 'gcp')
        plan = 'gcp-e2-micro-us-west1-a'
        body = dict(kind=jobs.LAUNCH_CONFIRM, previewId=key, planId=plan, confirmed=True)
        self.authorized_job(True, {'create:gcp/' + plan}, **body)
        self.authorized_job(False, {'create:oci', 'preview:gcp'}, **body)
        self.authorized_job(False, {'create:gcp/other'}, **body)

    def test_release_and_disk_are_distinct(self):
        key = self.fixture_job(jobs.LAUNCH_CONFIRM, 'oci')
        body = dict(kind=jobs.LAUNCH_STOP, launchId=key, previewId=str(uuid4()), confirmed=True)
        grant = 'release:oci/' + key
        self.authorized_job(True, {grant}, releaseMode='retain-boot', **body)
        self.authorized_job(False, {'release:oci/' + str(uuid4())}, releaseMode='retain-boot', **body)
        self.authorized_job(False, {grant}, releaseMode='delete-boot', **body)
        self.authorized_job(False, {'delete-boot:oci'}, releaseMode='delete-boot', **body)
        self.authorized_job(True, {grant, 'delete-boot:oci/' + key}, releaseMode='delete-boot', **body)
        body['launchId'] = self.fixture_job(jobs.LAUNCH_CONFIRM, 'gcp')
        self.authorized_job(False, {'release:gcp'}, **body)
        self.authorized_job(True, {'release:gcp', 'delete-boot:gcp'}, **body)

    def test_preview_and_unknown_writes(self):
        self.authorized_job(True, {'preview:oci'}, kind=jobs.LAUNCH_PREVIEW, provider='oci')
        self.authorized_job(False, {'preview:oci'}, kind=jobs.LAUNCH_PREVIEW, provider='gcp')
        self.authorized_job(False, {'preview:oci'}, kind='dismiss-job-alerts')

    def test_readonly_phone_survives_rejected_downgrade(self):
        self.grants()
        body = {'action': 'create', 'requestId': str(uuid4()), 'item': {'title': 'fixture'}}
        self.assertEqual(403, self.call('subscriptions', body, self.phone)[0])
        root = Path(device.__file__).parent
        backup = self.root / 'old-release'
        backup.mkdir()
        (backup / 'installed').write_text(f'device.py {root / "device.py"} hash\n')
        (backup / 'device.py').write_text('def paired_writer(): return True\n')
        check = runpy.run_path(str(root / 'policy-runtime.py'))['check']
        check(root)
        with self.assertRaisesRegex(ValueError, 'Incompatible'):
            check(root, backup)
        self.assertEqual(403, self.call('subscriptions', body, self.phone)[0])

    def test_phone_can_only_cancel_its_own_new_job(self):
        actor = b'first-device'
        job_id = str(uuid4())
        request = dict(kind=jobs.LAUNCH_PREVIEW, provider='gcp', requestId=job_id)
        jobs.enqueue(request, actor=actor)
        jobs.enqueue(request, actor=b'second-device')
        cancel = dict(kind=jobs.CANCEL_PENDING, confirmed=True, jobId=job_id, requestId=str(uuid4()))
        self.authorized_job(True, {'preview:gcp'}, **cancel)
        with self.assertRaises(jobs.RequestError):
            jobs.enqueue(cancel, actor=b'second-device')
        self.assertEqual('cancelled', jobs.enqueue(cancel, actor=actor)[1]['job']['status'])
        self.assertEqual('cancelled', jobs.enqueue(cancel, actor=actor)[1]['job']['status'])

    def test_external_project_jobs_are_outside_phone_delegation(self):
        key = self.fixture_job(jobs.LAUNCH_CONFIRM, 'gcp')
        with closing(jobs.connect()) as db, db:
            db.execute('CREATE TABLE project_api_v1_jobs (job_id TEXT PRIMARY KEY)')
            db.execute('INSERT INTO project_api_v1_jobs VALUES (?)', (key,))
        self.authorized_job(False, {'release:gcp','delete-boot:gcp'}, kind=jobs.LAUNCH_STOP,
                            launchId=key, previewId=str(uuid4()), confirmed=True)
