"""Tests for cluster connections (docker/kubeman_connections.py): pasted
credentials, kubeconfig generation for EKS, and SSM / SSH tunnels.

Run with:  python3 -m unittest discover -s tests -p "test_*.py"

AWS is replaced by tests/fixtures/fake_aws.py. The end-to-end tunnel tests
additionally need `openssl`, an `sshd` the test may start (root), and the
`kubernetes` Python package (used by tests/fixtures/kubectl_lite.py in place of
kubectl); they are skipped when those are missing.
"""
import base64
import importlib.util
import json
import os
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "docker" / "kubeman_connections.py"
FAKE_AWS = ROOT / "tests" / "fixtures" / "fake_aws.py"
KUBECTL_LITE = ROOT / "tests" / "fixtures" / "kubectl_lite.py"

PORTAL_EXPORT = """
export AWS_ACCESS_KEY_ID="ASIAXAMPLEXAMPLE0001"
export AWS_SECRET_ACCESS_KEY="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
export AWS_SESSION_TOKEN="IQoJb3JpZ2luX2VjEXAMPLE//////////wEaCXVzLWVhc3QtMSJHMEUCIQ=="
"""
STATIC_KEYS = "aws_access_key_id = AKIAIOSFODNN7EXAMPLE\naws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY\n"


def load_module(state_dir, **extra_env):
    for script in (FAKE_AWS, KUBECTL_LITE):  # Run directly (kubeconfig exec, test_connection).
        script.chmod(0o755)
    os.environ.update({
        "KUBEMAN_STATE_DIR": str(state_dir),
        "KUBEMAN_AWS_BIN": str(FAKE_AWS),
        "KUBEMAN_KUBECTL_BIN": str(KUBECTL_LITE),
        "FAKE_AWS_LOG": str(Path(state_dir).parent / "aws.log"),
        **extra_env,
    })
    spec = importlib.util.spec_from_file_location(f"connections_{id(state_dir)}", SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def free_tunnel_port():
    """A port pair (p, p + 1000) outside the ephemeral range, both free."""
    import random
    for _ in range(200):
        port = random.randint(20000, 27999)
        try:
            for candidate in (port, port + 1000):
                with socket.socket() as probe:
                    probe.bind(("0.0.0.0", candidate))
            return port
        except OSError:
            continue
    raise RuntimeError("no free port pair")


def wait_for(predicate, timeout=20, interval=0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class ConnectionTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        for name in ("FAKE_EKS_ENDPOINT", "FAKE_EKS_CA", "FAKE_SSM_FORWARD_TO", "KUBEMAN_TUNNEL_HOST", "KUBEMAN_TUNNEL_PORT_FIRST"):
            os.environ.pop(name, None)
        self.km = load_module(self.state)

    def tearDown(self):
        self.tmp.cleanup()

    def kubeconfig(self):
        return json.loads(self.km.KUBECONFIG_FILE.read_text())


class ParseCredentialsTest(ConnectionTestCase):
    def test_sso_portal_export_lines(self):
        creds = self.km.parse_credentials(PORTAL_EXPORT)
        self.assertEqual(creds["accessKeyId"], "ASIAXAMPLEXAMPLE0001")
        self.assertEqual(creds["secretAccessKey"], "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
        self.assertTrue(creds["sessionToken"].endswith("=="))

    def test_credentials_file_block(self):
        creds = self.km.parse_credentials("[default]\n" + STATIC_KEYS)
        self.assertEqual(creds, {"accessKeyId": "AKIAIOSFODNN7EXAMPLE", "secretAccessKey": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "sessionToken": "", "expiration": ""})

    def test_sts_json_and_export_credentials_json(self):
        sts = {"Credentials": {"AccessKeyId": "ASIAXAMPLEXAMPLE0002", "SecretAccessKey": "s" * 40, "SessionToken": "tok", "Expiration": "x"}}
        self.assertEqual(self.km.parse_credentials(json.dumps(sts))["accessKeyId"], "ASIAXAMPLEXAMPLE0002")
        exported = {"Version": 1, "AccessKeyId": "ASIAXAMPLEXAMPLE0003", "SecretAccessKey": "s" * 40, "SessionToken": "tok"}
        self.assertEqual(self.km.parse_credentials(json.dumps(exported))["sessionToken"], "tok")

    def test_powershell_and_windows_cmd(self):
        text = '$Env:AWS_ACCESS_KEY_ID="AKIAIOSFODNN7EXAMPLE"\n$Env:AWS_SECRET_ACCESS_KEY="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"'
        self.assertEqual(self.km.parse_credentials(text)["accessKeyId"], "AKIAIOSFODNN7EXAMPLE")
        text = "set AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE\nset AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        self.assertEqual(self.km.parse_credentials(text)["accessKeyId"], "AKIAIOSFODNN7EXAMPLE")

    def test_rejects_incomplete_or_invalid(self):
        for text, message in [
            ("", "Paste AWS credentials"),
            ("export AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE", "secret access key"),
            ("export AWS_ACCESS_KEY_ID=ASIAXAMPLEXAMPLE0001\nexport AWS_SECRET_ACCESS_KEY=" + "s" * 40, "session token"),
            ("export AWS_ACCESS_KEY_ID=nope\nexport AWS_SECRET_ACCESS_KEY=" + "s" * 40, "access key ID"),
            ("{not json", "not valid"),
        ]:
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, message):
                self.km.parse_credentials(text)


class KubeconfigTest(ConnectionTestCase):
    def test_pasted_keys_create_context_with_iam_auth(self):
        result = self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "credentials": STATIC_KEYS})
        conn = result["connection"]
        self.assertEqual(conn["context"], "prod")
        self.assertEqual(conn["auth"], "keys")
        self.assertEqual(conn["version"], "1.31")
        self.assertIn("private", result["warnings"][0])

        config = self.kubeconfig()
        self.assertEqual([c["name"] for c in config["contexts"]], ["prod"])
        self.assertNotIn("current-context", config)
        cluster = config["clusters"][0]["cluster"]
        self.assertEqual(cluster["server"], "https://ABC123.gr7.eu-central-1.eks.amazonaws.com")
        self.assertNotIn("tls-server-name", cluster)
        exec_ = config["users"][0]["user"]["exec"]
        self.assertEqual(exec_["args"], ["--profile", "kubeman-prod", "--region", "eu-central-1", "eks", "get-token",
                                         "--cluster-name", "prod", "--output", "json"])
        self.assertEqual(exec_["env"], [{"name": "AWS_SHARED_CREDENTIALS_FILE", "value": str(self.km.AWS_CREDENTIALS_FILE)}])

        # Secrets: only in the 0600 credentials file, never in connections.json or the kubeconfig.
        self.assertEqual(stat.S_IMODE(self.km.AWS_CREDENTIALS_FILE.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.km.SECRETS_DIR.stat().st_mode), 0o700)
        self.assertIn("[kubeman-prod]", self.km.AWS_CREDENTIALS_FILE.read_text())
        for path in (self.km.CONNECTIONS_FILE, self.km.KUBECONFIG_FILE):
            self.assertNotIn("wJalrXUtnFEMI", path.read_text())
        self.assertNotIn("certificateAuthority", json.dumps(self.km.list_public()))

    def test_exec_plugin_command_authenticates_with_stored_keys(self):
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "credentials": STATIC_KEYS})
        exec_ = self.kubeconfig()["users"][0]["user"]["exec"]
        env = {**os.environ, **{item["name"]: item["value"] for item in exec_["env"]},
               "AWS_ACCESS_KEY_ID": "AKIASHELLENVIRONMENT"}  # --profile must win over shell env keys
        out = subprocess.run([exec_["command"], *exec_["args"]], env=env, capture_output=True, text=True, check=True)
        token = json.loads(out.stdout)["status"]["token"]
        self.assertEqual(token, "k8s-aws-v1.prod.file:kubeman-prod:AKIAIOSFODNN7EXAMPLE.")

    def test_bad_keys_are_rejected_and_nothing_is_saved(self):
        bad = "aws_access_key_id = AKIABADBADBADBAD0000\naws_secret_access_key = " + "x" * 40
        with self.assertRaisesRegex(ValueError, "security token"):
            self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "credentials": bad})
        self.assertFalse(self.km.CONNECTIONS_FILE.exists())
        self.assertFalse(self.km.AWS_CREDENTIALS_FILE.exists())

    def test_unknown_cluster_is_reported(self):
        with self.assertRaisesRegex(ValueError, "No cluster found"):
            self.km.upsert({"clusterName": "missing", "region": "eu-central-1", "profile": "default"})

    def test_profile_with_role_and_switching_auth(self):
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "credentials": STATIC_KEYS})
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "profile": "ops",
                        "roleArn": "arn:aws:iam::123456789012:role/KubeMan"})
        exec_ = self.kubeconfig()["users"][0]["user"]["exec"]
        self.assertEqual(exec_["args"][:2], ["--profile", "ops"])
        self.assertEqual(exec_["args"][-2:], ["--role-arn", "arn:aws:iam::123456789012:role/KubeMan"])
        self.assertNotIn("env", exec_)
        self.assertNotIn("kubeman-prod", self.km.AWS_CREDENTIALS_FILE.read_text())  # keys forgotten

    def test_editing_keeps_stored_keys_when_not_repasted(self):
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "credentials": STATIC_KEYS})
        result = self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "tunnel": {"mode": "ssm", "target": "i-0123456789abcdef0"}})
        self.assertEqual(result["connection"]["auth"], "keys")
        self.assertIn("[kubeman-prod]", self.km.AWS_CREDENTIALS_FILE.read_text())

    def test_custom_context_names_and_merge_safety(self):
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "profile": "default"})
        self.km.upsert({"clusterName": "prod", "region": "us-east-1", "profile": "default", "context": "prod-us"})
        config = self.kubeconfig()
        self.assertEqual([c["name"] for c in config["contexts"]], ["prod", "prod-us"])
        # Cluster/user entries are namespaced so a same-named entry in ~/.kube/config cannot shadow them.
        self.assertEqual([c["name"] for c in config["clusters"]], ["kubeman/prod", "kubeman/prod-us"])

    def test_validation(self):
        base = {"clusterName": "prod", "region": "eu-central-1", "profile": "default"}
        for change, message in [
            ({"clusterName": ""}, "cluster name"),
            ({"region": "all"}, "single AWS region"),
            ({"profile": "", "credentials": ""}, "profile or paste"),
            ({"roleArn": "admin"}, "Role ARN"),
            ({"tunnel": {"mode": "ssm", "target": "10.0.0.5"}}, "instance ID"),
            ({"tunnel": {"mode": "ssh", "host": "bad host!", "privateKey": "x"}}, "hostname or IP"),
            ({"tunnel": {"mode": "ssh", "host": "10.0.0.5"}}, "SSH private key"),
            ({"tunnel": {"mode": "ssh", "host": "10.0.0.5", "privateKey": "-----BEGIN OPENSSH PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED"}}, "Passphrase"),
            ({"tunnel": {"mode": "vpn"}}, "none, ssm or ssh"),
        ]:
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, message):
                self.km.upsert({**base, **change})

    def test_tunnel_kubeconfig_and_commands(self):
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "profile": "ops",
                        "tunnel": {"mode": "ssm", "target": "i-0123456789abcdef0"}})
        self.km.upsert({"clusterName": "stage", "region": "eu-central-1", "profile": "ops",
                        "tunnel": {"mode": "ssh", "host": "10.0.1.20", "user": "ubuntu", "sshPort": "2222",
                                   "privateKey": "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----"}})
        config = self.kubeconfig()
        clusters = {c["name"]: c["cluster"] for c in config["clusters"]}
        self.assertEqual(clusters["kubeman/prod"]["server"], "https://kubeman-aws:17001")
        self.assertEqual(clusters["kubeman/prod"]["tls-server-name"], "abc123.gr7.eu-central-1.eks.amazonaws.com")
        self.assertEqual(clusters["kubeman/stage"]["server"], "https://kubeman-aws:17002")

        records = {r["context"]: r for r in self.km.load_connections()}
        argv, env = self.km.tunnel_command(records["prod"])
        self.assertEqual(argv[:5], [str(FAKE_AWS), "ssm", "start-session", "--target", "i-0123456789abcdef0"])
        self.assertEqual(json.loads(argv[argv.index("--parameters") + 1]),
                         {"host": ["abc123.gr7.eu-central-1.eks.amazonaws.com"], "portNumber": ["443"], "localPortNumber": ["18001"]})
        self.assertEqual(env["AWS_PROFILE"], "ops")

        argv, _ = self.km.tunnel_command(records["stage"])
        self.assertIn("127.0.0.1:18002:abc123.gr7.eu-central-1.eks.amazonaws.com:443", argv)
        self.assertEqual(argv[-1], "ubuntu@10.0.1.20")
        self.assertEqual(argv[argv.index("-p") + 1], "2222")
        key = self.km.ssh_key_path("stage")
        self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)

        # Ports stay stable on edit, and removing a connection frees its secrets.
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "profile": "ops",
                        "tunnel": {"mode": "ssm", "target": "i-0fedcba9876543210"}})
        self.assertEqual({r["context"]: r["tunnel"]["port"] for r in self.km.load_connections()}["prod"], 17001)
        self.km.remove("stage")
        self.assertFalse(key.exists())
        self.assertEqual([c["name"] for c in self.kubeconfig()["contexts"]], ["prod"])


class InstancesTest(ConnectionTestCase):
    def test_lists_running_instances_best_first_and_pins_the_chosen_bastion(self):
        request = {"clusterName": "prod", "region": "eu-central-1", "credentials": STATIC_KEYS}
        result = self.km.list_instances(request)
        self.assertEqual(result["vpcId"], "vpc-cluster")
        self.assertTrue(result["ssmStatusKnown"])
        order = [(i["instanceId"][-1], i["name"], i["ssm"], i["inClusterVpc"]) for i in result["instances"]]
        # Cluster VPC first (SSM online, offline, no agent), then other VPCs.
        self.assertEqual(order, [("c", "bastion", "online", True), ("d", "", "offline", True),
                                 ("b", "eks-node", "none", True), ("a", "other-vpc-box", "online", False)])
        self.assertEqual(result["pinned"], "")
        self.assertFalse(self.km.CONNECTIONS_FILE.exists())  # listing saves nothing
        self.assertFalse(self.km.AWS_CREDENTIALS_FILE.exists())

        # Saving an SSM connection pins its instance as the bastion for that account/region/VPC.
        self.km.upsert({**request, "tunnel": {"mode": "ssm", "target": "i-0000000000000000d", "targetName": "jump"}})
        self.assertEqual(self.km.load_connections()[0]["tunnel"]["targetName"], "jump")
        result = self.km.list_instances({"clusterName": "prod", "region": "eu-central-1"})  # stored keys reused
        self.assertEqual(result["pinned"], "i-0000000000000000d")
        self.assertEqual(result["instances"][0]["instanceId"], "i-0000000000000000d")
        self.assertTrue(result["instances"][0]["pinned"])

    def test_works_without_ssm_permission(self):
        os.environ["FAKE_SSM_DENIED"] = "1"
        try:
            result = self.km.list_instances({"clusterName": "prod", "region": "eu-central-1", "profile": "default"})
        finally:
            os.environ.pop("FAKE_SSM_DENIED")
        self.assertFalse(result["ssmStatusKnown"])
        self.assertEqual({i["ssm"] for i in result["instances"]}, {"unknown"})

    def test_unknown_cluster_still_lists(self):
        result = self.km.list_instances({"clusterName": "missing", "region": "eu-central-1", "profile": "default"})
        self.assertIn("No cluster found", result["clusterError"])
        self.assertEqual(len(result["instances"]), 4)


class ClusterAccessTest(ConnectionTestCase):
    def setUp(self):
        super().setUp()
        os.environ["FAKE_EKS_ACCESS_FILE"] = str(Path(self.tmp.name) / "access.json")
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "profile": "ops"})

    def tearDown(self):
        for name in ("FAKE_EKS_ACCESS_FILE", "FAKE_EKS_AUTH_MODE", "FAKE_EKS_ACCESS_DENIED", "FAKE_IAM_DENIED"):
            os.environ.pop(name, None)
        super().tearDown()

    def test_principal_for_assumed_roles_users_and_sso(self):
        os.environ["FAKE_IAM_DENIED"] = "1"
        self.assertEqual(self.km.principal_arns("arn:aws:iam::1:user/ci/deployer"),
                         ("arn:aws:iam::1:user/ci/deployer", "arn:aws:iam::1:user/deployer"))
        self.assertEqual(self.km.principal_arns("arn:aws:sts::1:assumed-role/Ops/me@x.com"),
                         ("arn:aws:iam::1:role/Ops", "arn:aws:iam::1:role/Ops"))
        env = self.km.identity_env(self.km.load_connections()[0])
        self.assertEqual(self.km.principal_arns("arn:aws:sts::1:assumed-role/AWSReservedSSO_Admin_ab12/me", env)[0],
                         "arn:aws:iam::1:role/aws-reserved/sso.amazonaws.com/AWSReservedSSO_Admin_ab12")
        os.environ.pop("FAKE_IAM_DENIED")
        env = self.km.identity_env(self.km.load_connections()[0])
        self.assertEqual(self.km.principal_arns("arn:aws:sts::1:assumed-role/Ops/me", env),
                         ("arn:aws:iam::123456789012:role/team/Ops", "arn:aws:iam::1:role/Ops"))

    def test_info_then_grant_then_grant_again(self):
        info = self.km.access_info("prod")
        self.assertEqual(info["authenticationMode"], "API_AND_CONFIG_MAP")
        self.assertIs(info["accessEntry"], False)
        self.assertEqual(info["principalArn"], "arn:aws:iam::123456789012:user/profile")
        self.assertIn("create-access-entry --cluster-name prod --principal-arn arn:aws:iam::123456789012:user/profile", info["commands"][0])
        self.assertIn("mapUsers", info["awsAuth"])
        result = self.km.grant_access("prod", "view")
        self.assertEqual(result, {"principalArn": "arn:aws:iam::123456789012:user/profile", "policy": "AmazonEKSViewPolicy", "createdEntry": True})
        info = self.km.access_info("prod")
        self.assertIs(info["accessEntry"], True)
        self.assertEqual(info["policies"], [{"policy": "AmazonEKSViewPolicy", "scope": "cluster", "namespaces": []}])
        self.assertFalse(self.km.grant_access("prod", "cluster-admin")["createdEntry"])  # entry exists: only the policy is added

    def test_config_map_only_cluster_and_denied_grant(self):
        os.environ["FAKE_EKS_AUTH_MODE"] = "CONFIG_MAP"
        info = self.km.access_info("prod")
        self.assertIsNone(info["accessEntry"])
        self.assertIn("authenticationMode=API_AND_CONFIG_MAP", info["commands"][0])
        with self.assertRaisesRegex(ValueError, "only reads aws-auth"):
            self.km.grant_access("prod")
        os.environ.pop("FAKE_EKS_AUTH_MODE")
        os.environ["FAKE_EKS_ACCESS_DENIED"] = "profile:ops"
        with self.assertRaisesRegex(ValueError, "Creating the access entry failed: .*AccessDenied"):
            self.km.grant_access("prod")
        with self.assertRaisesRegex(ValueError, "Pick one of"):
            self.km.grant_access("prod", "root")


class TerminalAwsTest(ConnectionTestCase):
    def test_terminal_gets_each_connections_aws_identity(self):
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "profile": "ops",
                        "roleArn": "arn:aws:iam::123456789012:role/eks-admin"})
        self.km.upsert({"clusterName": "dev", "region": "us-east-1", "credentials": STATIC_KEYS})
        env = json.loads(self.km.TERMINAL_ENV_FILE.read_text())
        self.assertEqual(env["prod"]["AWS_PROFILE"], "kubeman-role-prod")
        self.assertEqual(env["dev"]["AWS_PROFILE"], "kubeman-dev")  # the stored keys' own profile
        self.assertEqual(env["dev"]["AWS_SHARED_CREDENTIALS_FILE"], str(self.km.AWS_CREDENTIALS_FILE))
        self.assertEqual(env["dev"]["AWS_REGION"], "us-east-1")
        config = self.km.TERMINAL_AWS_CONFIG.read_text()
        self.assertIn("[profile kubeman-role-prod]\nrole_arn = arn:aws:iam::123456789012:role/eks-admin\nsource_profile = ops\n", config)
        self.assertNotIn("aws_secret_access_key", config)
        self.assertEqual(oct(self.km.TERMINAL_ENV_FILE.stat().st_mode & 0o777), "0o600")


class KubeconfigViewTest(ConnectionTestCase):
    def test_view_shows_the_tunnel_port_and_parses_as_yaml(self):
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "profile": "ops",
                        "tunnel": {"mode": "ssm", "target": "i-0123456789abcdef0"}})
        view = self.km.kubeconfig_view("prod")
        self.assertEqual(view["server"], "https://kubeman-aws:17001")
        self.assertEqual(view["tlsServerName"], "abc123.gr7.eu-central-1.eks.amazonaws.com")
        self.assertIn("server: https://kubeman-aws:17001", view["yaml"])
        self.assertIn("current-context: prod", view["yaml"])
        self.assertIn("(8 chars)", view["yaml"])  # CA shortened for display
        try:
            import yaml
        except ImportError:
            return
        config = yaml.safe_load(view["yaml"])
        self.assertEqual(config["users"][0]["user"]["exec"]["args"][:2], ["--profile", "ops"])
        self.assertEqual(config["clusters"][0]["cluster"]["tls-server-name"], "abc123.gr7.eu-central-1.eks.amazonaws.com")
        self.assertEqual(config["contexts"][0], {"name": "prod", "context": {"cluster": "kubeman/prod", "user": "kubeman/prod"}})

    def test_refresh_reads_the_cluster_again(self):
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "profile": "ops"})
        os.environ["FAKE_EKS_ENDPOINT"] = "https://NEW999.gr7.eu-central-1.eks.amazonaws.com"
        try:
            result = self.km.refresh("prod")
        finally:
            os.environ.pop("FAKE_EKS_ENDPOINT")
        self.assertEqual(result["changed"], ["endpoint"])
        self.assertEqual(self.kubeconfig()["clusters"][0]["cluster"]["server"], "https://NEW999.gr7.eu-central-1.eks.amazonaws.com")
        self.assertEqual(self.km.refresh("prod")["changed"], ["endpoint"])  # back to the fake default
        self.assertEqual(self.km.refresh("prod")["changed"], [])


class RelayTest(ConnectionTestCase):
    def test_relay_pipes_both_ways(self):
        target = socket.socket()
        target.bind(("127.0.0.1", 0))
        target.listen(1)

        def echo():
            conn, _ = target.accept()
            conn.sendall(conn.recv(100).upper())
            conn.close()

        threading.Thread(target=echo, daemon=True).start()
        port = free_port()
        relay = self.km.Relay(port, target.getsockname()[1], bind="127.0.0.1")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
                client.sendall(b"hello")
                self.assertEqual(client.recv(100), b"HELLO")
        finally:
            relay.close()
            target.close()


class ServiceApiTest(ConnectionTestCase):
    """HTTP routes of the kubeman-aws service (docker/aws-discovery-api.py)."""

    def setUp(self):
        super().setUp()
        import http.client
        sys.path.insert(0, str(ROOT / "docker"))
        sys.modules["kubeman_connections"] = self.km
        spec = importlib.util.spec_from_file_location("aws_service", ROOT / "docker" / "aws-discovery-api.py")
        self.svc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.svc)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.svc.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.http = lambda: http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=30)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        sys.modules.pop("kubeman_connections", None)
        sys.path.remove(str(ROOT / "docker"))
        super().tearDown()

    def call(self, method, path, body=None, header=True):
        conn = self.http()
        headers = {"Content-Type": "application/json"}
        if header:
            headers["X-KubeMan-Request"] = "1"
        conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        response = conn.getresponse()
        data = json.loads(response.read() or b"{}")
        conn.close()
        return response.status, data

    def test_routes(self):
        payload = {"clusterName": "prod", "region": "eu-central-1", "credentials": STATIC_KEYS}
        self.assertEqual(self.call("POST", "/connections", payload, header=False)[0], 403)
        status, data = self.call("POST", "/connections", payload)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["connection"]["context"], "prod")
        status, data = self.call("GET", "/connections")
        self.assertEqual([item["context"] for item in data["connections"]], ["prod"])
        self.assertNotIn("wJalrXUtnFEMI", json.dumps(data))
        status, data = self.call("POST", "/connections", {**payload, "region": "all"})
        self.assertEqual((status, data["error"]), (400, "Enter a single AWS region, e.g. eu-central-1"))
        self.assertEqual(self.call("POST", "/connections/test", {"context": "nope"})[0], 400)
        status, data = self.call("POST", "/connections/instances", {"clusterName": "prod", "region": "eu-central-1"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["instances"][0]["name"], "bastion")
        self.assertEqual(self.call("POST", "/connections/delete", {"context": "prod"}), (200, {"ok": True}))
        self.assertEqual(self.call("GET", "/connections")[1], {"connections": []})

    def test_discovery_accepts_pasted_credentials(self):
        status, data = self.call("POST", "/discover", {"region": "eu-central-1", "credentials": "garbage"})
        self.assertEqual(status, 400)
        self.assertIn("access key", data["error"])


# ----------------------------------------------------------- end to end ----

def _have_kubernetes_client():
    return importlib.util.find_spec("kubernetes") is not None


class FakeApiServer:
    """HTTPS server standing in for the EKS API, with a certificate valid only
    for `localhost` (no IP SAN) so connecting through 127.0.0.1 only works if
    the client honours tls-server-name."""

    def __init__(self, directory):
        self.tokens = []
        key, cert = directory / "api.key", directory / "api.crt"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-keyout", str(key), "-out", str(cert), "-subj", "/CN=kubernetes",
                        "-addext", "subjectAltName=DNS:localhost"], check=True, capture_output=True)
        self.ca_b64 = base64.b64encode(cert.read_bytes()).decode()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.tokens.append(self.headers.get("Authorization", ""))
                body = json.dumps({"major": "1", "minor": "31", "gitVersion": "v1.31.4-eks-test", "gitCommit": "abc",
                                   "gitTreeState": "clean", "buildDate": "2026-01-01T00:00:00Z", "goVersion": "go1.23",
                                   "compiler": "gc", "platform": "linux/amd64"}).encode()
                ok = self.path.rstrip("/") == "/version" and self.headers.get("Authorization", "").startswith("Bearer k8s-aws-v1.")
                self.send_response(200 if ok else 401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        # Handshake in the handler thread, so a client that never speaks TLS
        # (a port probe) cannot block accept().
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True, do_handshake_on_connect=False)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


@unittest.skipUnless(shutil.which("openssl") and _have_kubernetes_client(), "needs openssl and the kubernetes Python client")
class TunnelEndToEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.api = FakeApiServer(self.dir)
        self.km = load_module(self.dir / "state", FAKE_EKS_ENDPOINT=f"https://localhost:{self.api.port}",
                              FAKE_EKS_CA=self.api.ca_b64, KUBEMAN_TUNNEL_HOST="127.0.0.1",
                              KUBEMAN_TUNNEL_PORT_FIRST=str(free_tunnel_port()))
        self.manager = self.km.TunnelManager(interval=0.2)
        self.manager.start_background()

    def tearDown(self):
        self.manager.stop_all()
        self.api.close()
        for name in ("FAKE_EKS_ENDPOINT", "FAKE_EKS_CA", "KUBEMAN_TUNNEL_HOST", "KUBEMAN_TUNNEL_PORT_FIRST"):
            os.environ.pop(name, None)
        self.tmp.cleanup()

    def wait_up(self, context):
        ok = wait_for(lambda: self.manager.status(context)["state"] == "up")
        self.assertTrue(ok, self.manager.status(context))

    def test_ssm_tunnel_kubectl_through_relay(self):
        result = self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "credentials": STATIC_KEYS,
                                 "tunnel": {"mode": "ssm", "target": "i-0123456789abcdef0"}}, self.manager)
        self.assertEqual(result["warnings"], [])
        self.wait_up("prod")
        outcome = self.km.test_connection("prod", self.manager)
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(outcome["version"], "v1.31.4-eks-test")
        self.assertEqual([(item["step"], item["ok"]) for item in outcome["steps"]][:3], [("Tunnel", True), ("Network", True), ("Authentication", True)])
        self.assertIn("verified", outcome["steps"][1]["detail"])
        self.assertEqual(self.api.tokens[-1], "Bearer k8s-aws-v1.prod.file:kubeman-prod:AKIAIOSFODNN7EXAMPLE.")

        # The supervisor restarts a tunnel whose process dies.
        tunnel = self.manager.tunnels["prod"]
        os.killpg(tunnel.process.pid, 9)
        self.assertTrue(wait_for(lambda: tunnel.restarts >= 1 or tunnel.state != "up", timeout=10))
        self.wait_up("prod")
        self.assertTrue(self.km.test_connection("prod")["ok"])

    def test_diagnoses_a_bastion_that_cannot_reach_the_endpoint(self):
        os.environ["FAKE_EKS_ENDPOINT"] = f"https://localhost:{free_port()}"  # nothing listens there
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "profile": "default",
                        "tunnel": {"mode": "ssm", "target": "i-0123456789abcdef0"}}, self.manager)
        self.wait_up("prod")
        outcome = self.km.test_connection("prod", self.manager)
        self.assertFalse(outcome["ok"])
        self.assertEqual([(item["step"], item["ok"]) for item in outcome["steps"]], [("Tunnel", True), ("Network", False)])
        self.assertIn("bastion cannot reach", outcome["error"])

    def test_diagnoses_a_private_endpoint_without_tunnel(self):
        os.environ["FAKE_EKS_ENDPOINT"] = f"https://localhost:{free_port()}"
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "profile": "default"}, self.manager)
        outcome = self.km.test_connection("prod", self.manager)
        self.assertEqual(outcome["steps"][0]["step"], "Network")
        self.assertFalse(outcome["ok"])

    def test_without_tls_server_name_the_certificate_does_not_match(self):
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "profile": "default",
                        "tunnel": {"mode": "ssm", "target": "i-0123456789abcdef0"}}, self.manager)
        self.wait_up("prod")
        config = json.loads(self.km.KUBECONFIG_FILE.read_text())
        del config["clusters"][0]["cluster"]["tls-server-name"]
        broken = self.dir / "broken.kubeconfig"
        broken.write_text(json.dumps(config))
        result = subprocess.run([sys.executable, str(KUBECTL_LITE), "--kubeconfig", str(broken), "--context", "prod",
                                 "get", "--raw", "/version"], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("certificate", result.stderr.lower())

    def test_merged_kubeconfig_like_the_terminal(self):
        """The shell exports KUBECONFIG=<copy of ~/.kube/config>:<managed>; a
        same-named cluster entry in the user's file must not shadow ours."""
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "profile": "default",
                        "tunnel": {"mode": "ssm", "target": "i-0123456789abcdef0"}}, self.manager)
        self.wait_up("prod")
        mine = self.dir / "kubeconfig"
        mine.write_text(json.dumps({
            "apiVersion": "v1", "kind": "Config", "current-context": "local",
            "clusters": [{"name": "prod", "cluster": {"server": "https://127.0.0.1:1"}}],
            "users": [{"name": "prod", "user": {"token": "x"}}],
            "contexts": [{"name": "local", "context": {"cluster": "prod", "user": "prod"}}],
        }))
        env = {**os.environ, "KUBECONFIG": f"{mine}:{self.km.KUBECONFIG_FILE}"}
        result = subprocess.run([sys.executable, str(KUBECTL_LITE), "--context", "prod", "get", "--raw", "/version"],
                                env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("v1.31.4-eks-test", result.stdout)

    @unittest.skipUnless(shutil.which("sshd") or Path("/usr/sbin/sshd").exists(), "needs sshd")
    @unittest.skipUnless(hasattr(os, "geteuid") and os.geteuid() == 0, "starting sshd needs root")
    def test_ssh_tunnel(self):
        sshd = shutil.which("sshd") or "/usr/sbin/sshd"
        ssh_dir = self.dir / "sshd"
        ssh_dir.mkdir()
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(ssh_dir / "host")], check=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(ssh_dir / "client")], check=True)
        (ssh_dir / "authorized_keys").write_text((ssh_dir / "client.pub").read_text())
        os.chmod(ssh_dir / "authorized_keys", 0o600)
        port = free_port()
        (ssh_dir / "config").write_text(
            f"Port {port}\nListenAddress 127.0.0.1\nHostKey {ssh_dir / 'host'}\nPidFile {ssh_dir / 'pid'}\n"
            f"AuthorizedKeysFile {ssh_dir / 'authorized_keys'}\nStrictModes no\nPermitRootLogin prohibit-password\n"
            "PasswordAuthentication no\nAllowTcpForwarding yes\nUsePAM no\n")
        Path("/run/sshd").mkdir(exist_ok=True)
        server = subprocess.Popen([sshd, "-D", "-e", "-f", str(ssh_dir / "config")], stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(wait_for(lambda: self.km._port_open(port), timeout=10), "sshd did not start")
            self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "profile": "default",
                            "tunnel": {"mode": "ssh", "host": "127.0.0.1", "sshPort": str(port), "user": "root",
                                       "privateKey": (ssh_dir / "client").read_text()}}, self.manager)
            self.wait_up("prod")
            self.assertEqual(self.km.test_connection("prod")["version"], "v1.31.4-eks-test")
            self.assertIn("ssh-ed25519", self.km.KNOWN_HOSTS_FILE.read_text())  # host key pinned on first use

            # sshd going away is reported, and the tunnel comes back with it.
            server.terminate()
            server.wait(5)
            for pid in subprocess.run(["pgrep", "-f", f"sshd.*{ssh_dir}"], capture_output=True, text=True).stdout.split():
                os.kill(int(pid), 9)
            os.killpg(self.manager.tunnels["prod"].process.pid, 9)
            self.assertTrue(wait_for(lambda: self.manager.status("prod")["state"] == "down", timeout=10), self.manager.status("prod"))
            self.assertTrue(self.manager.status("prod")["message"])
            server = subprocess.Popen([sshd, "-D", "-e", "-f", str(ssh_dir / "config")], stderr=subprocess.DEVNULL)
            ok = wait_for(lambda: self.manager.status("prod")["state"] == "up", timeout=40)
            self.assertTrue(ok, self.manager.status("prod"))
            self.assertTrue(self.km.test_connection("prod")["ok"])
        finally:
            server.terminate()


if __name__ == "__main__":
    unittest.main()
