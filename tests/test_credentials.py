"""Tests for saved AWS credential sets (docker/kubeman_connections.py) and how
expired credentials surface in the cluster views (docker/kubeman_k8s.py).

Run with:  python3 -m unittest discover -s tests -p "test_*.py"
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from test_connections import load_module  # noqa: E402
from test_k8s import FAKE_KUBECTL, load_k8s  # noqa: E402

SSO_EXPORT = '''export AWS_ACCESS_KEY_ID="ASIAXAMPLEXAMPLE0001"
export AWS_SECRET_ACCESS_KEY="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
export AWS_SESSION_TOKEN="IQoJb3JpZ2luX2VjEXAMPLE=="'''
EXPIRED = SSO_EXPORT.replace("ASIAXAMPLEXAMPLE0001", "ASIAEXPIREDEXPIRED01")


class RecordingTunnels:
    def __init__(self):
        self.restarted = []

    def restart(self, contexts, items):
        self.restarted.append(sorted(contexts))

    def sync(self, items):
        pass

    def status(self, context):
        return {"state": "up"}


class CredentialSetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        for name in ("FAKE_KUBECTL_UNAUTHORIZED",):
            os.environ.pop(name, None)
        self.km = load_module(Path(self.tmp.name) / "state", KUBEMAN_KUBECTL_BIN=str(FAKE_KUBECTL))
        FAKE_KUBECTL.chmod(0o755)

    def tearDown(self):
        os.environ.pop("FAKE_KUBECTL_UNAUTHORIZED", None)
        sys.modules.pop("kubeman_connections", None)
        self.tmp.cleanup()

    def test_save_with_estimated_lifetime(self):
        saved = self.km.save_credset({"name": "Prod admin (SSO)", "credentials": SSO_EXPORT, "validForMinutes": 60})["credential"]
        self.assertEqual(saved["id"], "prod-admin-sso")
        self.assertEqual((saved["status"], saved["temporary"], saved["expiresEstimated"], saved["accessKeyTail"]), ("ok", True, True, "0001"))
        minutes = (datetime.fromisoformat(saved["expiresAt"]) - datetime.now(timezone.utc)).total_seconds() / 60
        self.assertTrue(58 < minutes <= 60)
        self.assertIn("[kubeman-cred-prod-admin-sso]", self.km.AWS_CREDENTIALS_FILE.read_text())
        self.assertNotIn("wJalrXUtnFEMI", self.km.CREDSETS_FILE.read_text())
        self.assertEqual(stat.S_IMODE(self.km.CREDSETS_FILE.stat().st_mode), 0o600)
        # Same name again gets its own id.
        again = self.km.save_credset({"name": "Prod admin (SSO)", "credentials": SSO_EXPORT})["credential"]
        self.assertEqual(again["id"], "prod-admin-sso-2")
        self.assertEqual(again["expiresAt"], "")  # no lifetime given, none known

    def test_exact_expiry_from_sts_json(self):
        sts = {"Credentials": {"AccessKeyId": "ASIAXAMPLEXAMPLE0002", "SecretAccessKey": "s" * 40, "SessionToken": "t",
                               "Expiration": "2099-01-01T10:00:00+00:00"}}
        saved = self.km.save_credset({"name": "ci", "credentials": json.dumps(sts), "validForMinutes": 60})["credential"]
        self.assertEqual((saved["expiresAt"], saved["expiresEstimated"]), ("2099-01-01T10:00:00+00:00", False))

    def test_connections_use_the_set_and_refresh_when_it_is_replaced(self):
        cred_id = self.km.save_credset({"name": "sso", "credentials": SSO_EXPORT})["credential"]["id"]
        tunnels = RecordingTunnels()
        result = self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "credentialId": cred_id,
                                 "tunnel": {"mode": "ssm", "target": "i-0123456789abcdef0"}}, tunnels)
        self.assertEqual((result["connection"]["auth"], result["connection"]["credentialName"]), ("credentials", "sso"))
        exec_ = json.loads(self.km.KUBECONFIG_FILE.read_text())["users"][0]["user"]["exec"]
        self.assertEqual(exec_["args"][:2], ["--profile", f"kubeman-cred-{cred_id}"])
        env = {**os.environ, **{item["name"]: item["value"] for item in exec_["env"]}}
        token = json.loads(subprocess.run([exec_["command"], *exec_["args"]], env=env, capture_output=True, text=True, check=True).stdout)
        self.assertIn("ASIAXAMPLEXAMPLE0001", token["status"]["token"])
        # SSM tunnel environment uses the set too.
        argv, tunnel_env = self.km.tunnel_command(self.km.load_connections()[0])
        self.assertEqual(tunnel_env["AWS_PROFILE"], f"kubeman-cred-{cred_id}")
        # Fresh keys: every user of the set is refreshed, and its tunnel restarted.
        fresh = SSO_EXPORT.replace("ASIAXAMPLEXAMPLE0001", "ASIAXAMPLEXAMPLE0009")
        updated = self.km.save_credset({"id": cred_id, "credentials": fresh, "validForMinutes": 480}, tunnels)
        self.assertEqual(updated["refreshed"], ["prod"])
        self.assertEqual(tunnels.restarted, [["prod"]])
        self.assertEqual(updated["credential"]["name"], "sso")
        self.assertIn("ASIAXAMPLEXAMPLE0009", self.km.AWS_CREDENTIALS_FILE.read_text())
        # Instances can be listed with the set.
        self.assertEqual(len(self.km.list_instances({"clusterName": "prod", "region": "eu-central-1", "credentialId": cred_id})["instances"]), 4)
        # A set in use cannot be deleted.
        with self.assertRaisesRegex(ValueError, "Still used by prod"):
            self.km.delete_credset(cred_id)
        self.km.remove("prod")
        self.assertEqual(self.km.delete_credset(cred_id), {"ok": True})
        self.assertNotIn("kubeman-cred-", self.km.AWS_CREDENTIALS_FILE.read_text())

    def test_expired_keys_are_reported_and_cannot_be_saved(self):
        with self.assertRaisesRegex(ValueError, "expired"):
            self.km.save_credset({"name": "old", "credentials": EXPIRED})
        cred_id = self.km.save_credset({"name": "sso", "credentials": SSO_EXPORT})["credential"]["id"]
        # The keys expire later: simulate by swapping the stored key.
        self.km.store_credset_keys(cred_id, self.km.parse_credentials(EXPIRED))
        checked = self.km.check_credset(cred_id)["credential"]
        self.assertEqual(checked["status"], "expired")
        self.assertIn("expired", checked["message"])

    def test_tiles_explain_expired_credentials(self):
        cred_id = self.km.save_credset({"name": "Prod SSO", "credentials": SSO_EXPORT})["credential"]["id"]
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "credentialId": cred_id})
        k8s = load_k8s(self.km)
        os.environ["FAKE_KUBECTL_UNAUTHORIZED"] = "1"
        # Valid keys but the cluster refuses the identity → access entry hint.
        with self.assertRaises(ValueError) as caught:
            k8s.overview("prod")
        self.assertEqual(caught.exception.details["code"], "unauthorized")
        # Expired keys → say so, and name the credential set to refresh.
        k8s._diagnosis.clear()
        self.km.store_credset_keys(cred_id, self.km.parse_credentials(EXPIRED))
        with self.assertRaises(ValueError) as caught:
            k8s.events("prod")
        self.assertEqual(caught.exception.details["code"], "credentials_expired")
        self.assertEqual(caught.exception.details["credentialId"], cred_id)
        self.assertIn("“Prod SSO” have expired", str(caught.exception))
        self.assertEqual(self.km.get_credset(cred_id)["status"], "expired")


if __name__ == "__main__":
    unittest.main()
