"""Isolated tests for the Windows IAP access helper."""

from base64 import b64encode
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import gcp_iap_ssh as helper


KIND = b"ssh-ed25519"
KEY = KIND.decode() + " " + b64encode(len(KIND).to_bytes(4, "big") + KIND + b"sample").decode()


class SshPreflightTest(unittest.TestCase):
    def test_single_line_key_type_and_blob_are_bound(self):
        self.assertEqual(helper.public_key(KEY + " client"), tuple(KEY.split()))
        self.assertIsNone(helper.public_key(KEY.replace("ssh-ed25519", "ssh-rsa")))
        self.assertIsNone(helper.public_key('ssh-ed25519 invalid="x"'))

    def test_metadata_keys_must_match_instance_user_and_expiry(self):
        key = tuple(KEY.split())
        self.assertTrue(helper.instance_key({"ssh-keys": f"debian:{KEY}"}, "debian", key, 0))
        values = {"ssh-keys": f'debian:{KEY}\tgoogle-ssh\t{{"userName":"debian","expireOn":"2026-12-01T12:00:00+0000"}}'}
        self.assertTrue(helper.instance_key(values, "debian", key, 0))
        self.assertFalse(helper.instance_key(values, "debian", key, 1_900_000_000))
        self.assertFalse(helper.instance_key(values, "other", key, 0))

    def test_project_metadata_keys_alone_are_insufficient(self):
        args = SimpleNamespace(identity=Path("id"), user="debian")
        with patch.object(helper, "key_file", return_value=tuple(KEY.split())):
            with self.assertRaisesRegex(helper.PreflightError, "原实例 ssh-keys"):
                helper.login_preflight(None, args, "/unused", {}, {"ssh-keys": f"debian:{KEY}"}, "project")

    def test_oslogin_uses_connecting_user_profile_and_resource_permission(self):
        args = SimpleNamespace(identity=Path("id"), user="debian", account="owner@example.org")
        profile = {"posixAccounts": [{"username": "debian", "operatingSystemType": "LINUX"}],
                   "sshPublicKeys": {"key": {"key": KEY}}}
        session = object()
        with (patch.object(helper, "key_file", return_value=tuple(KEY.split())),
              patch.object(helper.gce, "_read", side_effect=[{"permissions": [helper.LOGIN_PERMISSIONS[0]]}, profile]) as read):
            self.assertIn("OS Login", helper.login_preflight(session, args, "/instances/123", {},
                                                              {"enable-oslogin": "TRUE"}, "project"))
            self.assertTrue(read.call_args_list[0].args[-1].endswith("/instances/123/testIamPermissions"))
            self.assertTrue(read.call_args_list[1].args[-1].endswith("/users/owner%40example.org/loginProfile"))
            self.assertIs(read.call_args_list[1].args[0], session)
        profile["sshPublicKeys"]["key"]["expirationTimeUsec"] = "9000000"
        self.assertFalse(helper.profile_key(profile, "debian", tuple(KEY.split()), 10))

    def test_mismatched_instance_metadata_stops_before_network_advice(self):
        project = "sample-project"
        base = helper.gce._project_path(project)
        region = "us-west1"
        profile = SimpleNamespace(region=region)
        evidence = SimpleNamespace(project=project, instance_id="123", disk_id="456")
        network, subnet = helper.gce._network_paths(base, region)
        vm = {"status": "RUNNING", "networkInterfaces": [{"network": network, "subnetwork": subnet,
                                                           "networkIP": "10.1.2.3"}]}
        zone = f"{base}/zones/us-west1-a"
        with (patch.object(helper.lifecycle, "_binding", return_value=(profile, "vm", evidence, zone)),
              patch.object(helper.lifecycle, "_owned_pair", return_value=vm) as owned,
              patch.object(helper.gce, "_session", return_value=nullcontext(object())),
              patch.object(helper.gce, "_read", return_value={"id": "789"}) as read):
            with self.assertRaisesRegex(helper.PreflightError, "原实例 ID 不匹配"):
                helper.owner_preflight({}, "launch", {})
        self.assertIs(owned.call_args.args[3], evidence)
        self.assertTrue(read.call_args.args[-1].endswith("/instances/123"))

    def test_firewall_hint_checks_iap_prefix_and_ssh_port(self):
        rule = {"direction": "INGRESS", "sourceRanges": ["35.235.240.0/20"],
                "allowed": [{"IPProtocol": "tcp", "ports": ["20-23"]}]}
        self.assertTrue(helper.firewall_hint({"firewalls": [rule]}).startswith("可见"))
        self.assertTrue(helper.firewall_hint({"firewalls": [{**rule, "sourceRanges": ["0.0.0.0/32"]}]}).startswith("未见"))

    def test_iap_probe_context_is_distinct_from_unconditional_grant(self):
        with patch.object(helper.gce, "_request", return_value={"permissions": []}) as read:
            self.assertIn("destination.port", helper.iap_hint(object(), "111", "us-west1-a", "222"))
            self.assertTrue(read.call_args.args[2].endswith("/projects/111/iap_tunnel/zones/us-west1-a/instances/222:testIamPermissions"))

    def test_ssh_command_uses_numeric_iap_target_and_only_the_pinned_host(self):
        cmd = helper.ssh_command("ssh.exe", ["D:/sdk/python.exe", "D:/sdk/gcloud.py"], "owner@example.org", "debian",
                                 "sample-project", "us-west1-a", "123456", Path("key"), Path("C:/temp space/known_hosts"))
        self.assertEqual(cmd[:3], ["ssh.exe", "-F", "NUL"])
        self.assertIn("StrictHostKeyChecking=yes", cmd)
        self.assertIn("GlobalKnownHostsFile=NUL", cmd)
        self.assertIn('UserKnownHostsFile="C:/temp space/known_hosts"', cmd)
        self.assertIn("HostKeyAlias=gce-123456", cmd)
        self.assertIn("start-iap-tunnel 123456 22 --listen-on-stdin", next(p for p in cmd if p.startswith("ProxyCommand=")))
        self.assertEqual(cmd[-1], "debian@gce-123456")


if __name__ == "__main__":
    unittest.main()
