from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import oci_access as access


JOB = "00000000-0000-4000-8000-000000000002"
INSTANCE = "ocid1.instance.oc1.phx.exampletest"


def target():
    return {"status": "matched", "jobId": JOB, "instanceId": INSTANCE, "region": access.REGION,
            "state": "RUNNING", "loginKey": "ssh-ed25519 AAAA",
            "vnics": {"status": "ok", "items": [{"primary": True, "state": "ATTACHED",
                       "connectionStatus": "ok", "privateIp": "10.2.3.4", "publicIp": None}]}}


class AccessTests(unittest.TestCase):
    def test_exact_live_binding_and_address(self):
        with patch.object(access, "live", return_value=target()):
            address, alias, _ = access.verified_target(JOB, INSTANCE, None)
            self.assertEqual(address, "10.2.3.4")
            self.assertNotIn(INSTANCE, alias)
            with self.assertRaisesRegex(access.Blocked, "instance_job_region_mismatch"):
                access.verified_target(JOB, INSTANCE + "other", None)

    def test_public_untrusted_or_stopped_target_rejected(self):
        result = target()
        primary = result["vnics"]["items"][0]
        for field, invalid in (("publicIp", "192.0.2.44"), ("connectionStatus", "denied_or_missing"),
                               ("privateIp", "127.0.0.1")):
            valid = primary[field]
            primary[field] = invalid
            with self.subTest(field=field), self.assertRaises(access.Blocked):
                access.private_ip(result)
            primary[field] = valid
        with patch.object(access, "live", return_value=dict(result, state="STOPPED")):
            with self.assertRaisesRegex(access.Blocked, "instance_not_running"):
                access.verified_target(JOB, INSTANCE, None)

    def test_configuration_uses_instance_local_pin_and_no_agent(self):
        with TemporaryDirectory() as work:
            directory = Path(work)
            ssh_settings = directory / "hosts.ssh"
            ssh_settings.write_text("Host cloud-ops-origin\n  HostName origin.example.invalid\n", encoding="utf-8")
            with patch.object(access, "HOSTS", ssh_settings):
                settings = access.write_config(directory, "10.2.3.4", "target-test", "ssh-ed25519 AAAA",
                                               directory / "identity")
            config = settings.read_text(encoding="utf-8")
            for option in ("ProxyJump cloud-ops-origin", "HostKeyAlias target-test", "StrictHostKeyChecking yes",
                           "IdentityAgent none", "IdentitiesOnly yes", "ForwardAgent no",
                           "GlobalKnownHostsFile none", "UpdateHostKeys no"):
                self.assertIn(option, config)
            self.assertEqual((directory / "known_hosts").read_text(), "target-test ssh-ed25519 AAAA\n")


if __name__ == "__main__":
    unittest.main()
