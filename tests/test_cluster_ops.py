"""Nodes, YAML editing, AWS dependency checks and the audit client/archive
(docker/kubeman_nodes.py, kubeman_edit.py, kubeman_awsdeps.py, kubeman_audit.py),
with kubectl and aws replaced by tests/fixtures/fake_kubectl.py and fake_aws.py.
The audit tests run the real identity service.

Run with:  python3 -m unittest discover -s tests -p "test_*.py"
"""
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FAKE_KUBECTL = ROOT / "tests" / "fixtures" / "fake_kubectl.py"
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "docker"))
from test_connections import STATIC_KEYS, load_module  # noqa: E402
from test_k8s import load_k8s  # noqa: E402

try:
    import yaml  # noqa: F401
    HAVE_YAML = True
except ImportError:
    HAVE_YAML = False


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / "docker" / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class OpsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        FAKE_KUBECTL.chmod(0o755)
        for name in ("FAKE_KUBECTL_FORBID", "FAKE_KUBECTL_NO_METRICS", "FAKE_KUBECTL_READONLY", "FAKE_KUBECTL_PDB", "FAKE_KUBECTL_LOG"):
            os.environ.pop(name, None)
        self.km = load_module(Path(self.tmp.name) / "state", KUBEMAN_KUBECTL_BIN=str(FAKE_KUBECTL))
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "credentials": STATIC_KEYS})
        self.k8s = load_k8s(self.km)
        sys.modules["kubeman_k8s"] = self.k8s
        sys.modules["kubeman_flow"] = load("kubeman_flow", "kubeman_flow.py")

    def tearDown(self):
        for name in ("kubeman_connections", "kubeman_k8s", "kubeman_flow", "kubeman_nodes", "kubeman_edit", "kubeman_awsdeps", "kubeman_audit"):
            sys.modules.pop(name, None)
        for name in ("KUBEMAN_KUBECTL_BIN", "FAKE_KUBECTL_NET", "FAKE_KUBECTL_LOG", "FAKE_KUBECTL_READONLY", "FAKE_KUBECTL_PDB", "FAKE_S3_DIR"):
            os.environ.pop(name, None)
        self.tmp.cleanup()


class NodesTest(OpsCase):
    def setUp(self):
        super().setUp()
        os.environ["FAKE_KUBECTL_NET"] = str(Path(self.tmp.name) / "net")
        self.nodes = load("kubeman_nodes", "kubeman_nodes.py")

    def test_inventory_usage_and_issues(self):
        first = self.nodes.nodes("prod")
        self.k8s.clear_cache("prod")
        view = self.nodes.nodes("prod")  # second sample: network rates
        rows = {row["name"]: row for row in view["nodes"]}
        good, bad = rows["ip-10-0-4-21"], rows["ip-10-0-5-88"]
        self.assertEqual(view["nodes"][0]["name"], "ip-10-0-5-88")  # problems first
        self.assertEqual((good["group"], good["capacityType"], good["instanceType"], good["zone"], good["instanceId"]),
                         ({"kind": "Managed node group", "name": "general"}, "on-demand", "m6i.large", "eu-central-1a", "i-0aaa1111bbbb2222c"))
        self.assertEqual((bad["group"]["kind"], bad["capacityType"], bad["arch"]), ("Karpenter", "spot", "arm64"))
        self.assertEqual(good["cpu"]["allocatable"], 1930)
        self.assertEqual(good["cpu"]["used"], 850)
        self.assertEqual(good["pods"]["running"], 5)  # the Succeeded job pod doesn't count
        self.assertEqual(good["memory"]["requested"], 2 * 128 * 1048576)  # orders-api ×2 request 128Mi
        self.assertEqual(good["percent"]["disk"], 90.0)
        self.assertEqual(good["network"]["rxRate"] > 0, True)
        self.assertIsNone(first["nodes"][1]["network"]["rxRate"])
        self.assertEqual(good["pids"], {"max": 4194304, "running": 412})
        titles = [issue["title"] for issue in good["issues"]]
        self.assertIn("Disk 90% full", titles)
        bad_titles = [issue["title"] for issue in bad["issues"]]
        self.assertEqual(bad_titles[:2], ["Not ready", "Cordoned"])
        self.assertIn("kubelet 1.29 is behind the control plane (1.31)", bad_titles)
        self.assertFalse(bad["healthy"])
        self.assertIsNone(bad["disk"])  # kubelet stats unavailable for that node
        summary = view["summary"]
        self.assertEqual((summary["nodes"], summary["ready"], summary["cordoned"], summary["spot"]), (2, 1, 1, 1))
        self.assertEqual(summary["cpu"]["allocatable"], 1930 + 3920)
        self.assertEqual({group["name"] for group in summary["groups"]}, {"general", "spot-pool"})
        self.assertTrue(view["metrics"])
        self.assertTrue(view["kubeletStats"])

    def test_detail_and_actions(self):
        detail = self.nodes.node_detail("prod", "ip-10-0-4-21")
        self.assertEqual(len(detail["podList"]), 5)
        self.assertEqual(detail["topImages"][0]["name"], "public.ecr.aws/nginx/nginx:1.27")
        self.assertEqual(detail["labels"]["eks.amazonaws.com/nodegroup"], "general")
        log = Path(self.tmp.name) / "kubectl.log"
        os.environ["FAKE_KUBECTL_LOG"] = str(log)
        self.assertEqual(self.nodes.node_action("prod", "ip-10-0-4-21", "cordon", user="ann@example.com")["message"], "node/ip-10-0-4-21 cordoned")
        self.nodes.node_action("prod", "ip-10-0-4-21", "drain", user="ann@example.com")
        self.assertEqual(json.loads(log.read_text().splitlines()[1]), ["drain", "ip-10-0-4-21", "--ignore-daemonsets", "--delete-emptydir-data", "--timeout=150s"])
        os.environ["FAKE_KUBECTL_PDB"] = "1"
        with self.assertRaisesRegex(ValueError, "PodDisruptionBudget"):
            self.nodes.node_action("prod", "ip-10-0-4-21", "drain")
        with self.assertRaisesRegex(ValueError, "Unknown node action"):
            self.nodes.node_action("prod", "ip-10-0-4-21", "reboot")
        self.assertEqual([h["action"] for h in self.nodes.node_detail("prod", "ip-10-0-4-21")["history"]], ["drain", "drain", "cordon"])
        with self.assertRaisesRegex(ValueError, "no longer exists"):
            self.nodes.node_detail("prod", "ip-10-9-9-9")


@unittest.skipUnless(HAVE_YAML, "PyYAML not installed")
class EditTest(OpsCase):
    def setUp(self):
        super().setUp()
        self.edit = load("kubeman_edit", "kubeman_edit.py")

    def test_edit_review_apply_versions_restore(self):
        view = self.edit.editable("prod", "shop", "Deployment", "orders-api")
        text = view["yaml"]
        self.assertNotIn("status:", text)
        self.assertNotIn("uid:", text)
        self.assertIn("resourceVersion: '1001'", text)
        edited = text.replace("replicas: 2", "replicas: 4")
        review = self.edit.review("prod", "shop", "Deployment", "orders-api", edited)
        self.assertEqual((review["added"], review["removed"], review["changed"]), (1, 1, True))
        self.assertIn("+  replicas: 4", review["diff"])
        log = Path(self.tmp.name) / "kubectl.log"
        os.environ["FAKE_KUBECTL_LOG"] = str(log)
        result = self.edit.apply("prod", "shop", "Deployment", "orders-api", edited, user="ann@example.com")
        self.assertEqual(json.loads(log.read_text()), ["replace", "Deployment", "orders-api"])
        versions = self.edit.versions("prod", "shop", "Deployment", "orders-api")
        self.assertEqual([(v["id"], v["user"], v["action"]) for v in versions], [(result["version"], "ann@example.com", "edit")])
        saved = self.edit.version("prod", "shop", "Deployment", "orders-api", result["version"])
        self.assertIn("replicas: 2", saved["before"])
        self.assertIn("replicas: 4", saved["after"])
        restored = self.edit.restore("prod", "shop", "Deployment", "orders-api", result["version"], user="bob@example.com")
        self.assertEqual(restored["ok"], True)
        self.assertEqual([v["action"] for v in self.edit.versions("prod", "shop", "Deployment", "orders-api")], ["restore", "edit"])
        history = self.k8s.history("prod", "shop", "Deployment", "orders-api")
        self.assertEqual([(h["action"], h["user"]) for h in history], [("restore", "bob@example.com"), ("edit", "ann@example.com")])

    def test_refusals(self):
        text = self.edit.editable("prod", "shop", "Deployment", "orders-api")["yaml"]
        cases = [
            ("kind: [unclosed", "Not valid YAML"),
            (text.replace("name: orders-api", "name: other-api", 1), "must stay Deployment shop/orders-api"),
            (text + "\n---\nkind: Service\n", "exactly one object"),
            (text.replace("resourceVersion: '1001'", "resourceVersion: '999'"), "Someone changed this object"),
            (text.replace("replicas: 2", "replicas: -1"), "spec.replicas: Invalid value"),
        ]
        for body, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.edit.review("prod", "shop", "Deployment", "orders-api", body)
        with self.assertRaisesRegex(ValueError, "Unsupported kind"):
            self.edit.editable("prod", "shop", "Secret", "x")
        os.environ["FAKE_KUBECTL_READONLY"] = "1"
        with self.assertRaisesRegex(ValueError, "needs write access"):
            self.edit.apply("prod", "shop", "Deployment", "orders-api", text)
        self.assertEqual(self.edit.versions("prod", "shop", "Deployment", "orders-api"), [])
        self.assertFalse(self.k8s.history("prod", "shop", "Deployment", "orders-api")[0]["ok"])

    def test_multiline_strings_stay_readable(self):
        self.assertEqual(self.edit.to_yaml({"data": {"script": "echo one\necho two\n"}}), "data:\n  script: |\n    echo one\n    echo two\n")


class DependenciesTest(OpsCase):
    def setUp(self):
        super().setUp()
        self.deps = load("kubeman_awsdeps", "kubeman_awsdeps.py")

    def test_checks_only_in_the_clusters_account_and_region(self):
        results = self.deps.verify("prod", "shop")["results"]
        rds = results["RDS/payments-db"]
        self.assertEqual((rds["state"], rds["status"], rds["sameVpc"]), ("found", "available", True))
        self.assertIn("aurora-postgresql 15.4", rds["summary"])
        legacy = results["RDS/legacy"]  # via an ExternalName service
        self.assertEqual(legacy["sameVpc"], False)
        self.assertEqual({issue[1] for issue in legacy["issues"]} >= {"Publicly accessible from the internet", "Status: stopped"}, True)
        sqs = results["SQS/payment-events"]
        self.assertEqual(sqs["metrics"], {"waiting": 1520, "inFlight": 12, "delayed": 0})
        self.assertIn(["Dead-letter queue", "payment-events-dlq"], sqs["facts"])
        self.assertIn(["warning", "1,520 messages waiting"], sqs["issues"])
        self.assertEqual(results["ElastiCache/sessions"]["sameVpc"], True)
        self.assertEqual(results["DynamoDB/reports"]["state"], "denied")
        s3 = results["S3/shop-uploads"]
        self.assertEqual(s3["summary"], "bucket in us-west-2")
        self.assertNotIn("External/api.stripe.com", results)  # not an AWS resource: not looked up

    def test_other_account_or_region_is_not_checked(self):
        record = self.km.load_connections()[0]
        record["accountId"] = "123456789012"
        other_account = self.deps.check({}, record, "SQS", "q", "arn:aws:sqs:eu-central-1:999999999999:q")
        self.assertEqual((other_account["state"], other_account["summary"]), ("outside", "account 999999999999 — not checked"))
        other_region = self.deps.check({}, record, "RDS", "db", "db.abc.us-east-1.rds.amazonaws.com")
        self.assertEqual(other_region["state"], "outside")
        missing = self.deps.check(self.km.identity_env(record), record, "S3", "missing-bucket", "missing-bucket")
        self.assertEqual(missing["state"], "missing")


class AuditTest(OpsCase):
    """The cluster service's audit client against the real identity service."""

    def setUp(self):
        super().setUp()
        identity_spec = importlib.util.spec_from_file_location("identity_for_audit", ROOT / "docker" / "bootstrap-api.py")
        os.environ["KUBEMAN_DATA_DIR"] = str(Path(self.tmp.name) / "identity")
        self.identity = importlib.util.module_from_spec(identity_spec)
        identity_spec.loader.exec_module(self.identity)
        self.identity.init_db()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.server = ThreadingHTTPServer(("127.0.0.1", port), self.identity.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        os.environ["KUBEMAN_IDENTITY_URL"] = f"http://127.0.0.1:{port}"
        os.environ["FAKE_S3_DIR"] = str(Path(self.tmp.name) / "s3")
        self.audit = load("kubeman_audit", "kubeman_audit.py")

    def tearDown(self):
        self.server.shutdown()
        os.environ.pop("KUBEMAN_IDENTITY_URL", None)
        os.environ.pop("KUBEMAN_DATA_DIR", None)
        super().tearDown()

    def events(self):
        with self.identity.tx() as conn:
            return self.identity.list_audit(conn, 100)["events"]

    def test_record_flush_and_outbox(self):
        self.audit.record("ann@example.com", "k8s.restart", "shop/Deployment/api", {"x": 1}, cluster="prod")
        self.assertEqual(self.audit.flush(), 1)
        event = self.events()[0]
        self.assertEqual((event["actor"], event["action"], event["cluster"], event["source"]), ("ann@example.com", "k8s.restart", "prod", "cluster"))
        # Identity service down: kept in the outbox, sent with the next batch.
        self.audit.IDENTITY_URL = "http://127.0.0.1:9"
        self.audit.record("bob@example.com", "k8s.scale", "shop/Deployment/api")
        self.assertEqual(self.audit.flush(), 0)
        self.assertTrue(self.audit.OUTBOX.exists())
        self.audit.IDENTITY_URL = os.environ["KUBEMAN_IDENTITY_URL"]
        self.audit.record("bob@example.com", "k8s.delete", "shop/Pod/x")
        self.assertEqual(self.audit.flush(), 1)
        self.assertFalse(self.audit.OUTBOX.exists())
        self.assertEqual([e["action"] for e in self.events()[:2]], ["k8s.delete", "k8s.scale"])

    def test_ship_to_s3_and_test_write(self):
        self.km.save_credset({"name": "archive", "credentials": STATIC_KEYS})
        credential = self.km.load_credsets()[0]["id"]
        self.audit.record("ann@example.com", "k8s.restart", "shop/Deployment/api", cluster="prod")
        self.audit.flush()
        self.assertEqual(self.audit.ship_once()["reason"], "disabled")
        with self.identity.tx() as conn:
            self.identity.update_audit_settings(conn, {"email": "admin@example.com"}, {"s3": {
                "enabled": True, "bucket": "acme-audit", "prefix": "kubeman/audit", "region": "eu-central-1", "credentialId": credential}})
        result = self.audit.ship_once(force=True)
        self.assertEqual(result["shipped"], 2)  # the restart and the settings change
        uploaded = list((Path(self.tmp.name) / "s3" / "acme-audit" / "kubeman" / "audit").rglob("*.jsonl"))
        self.assertEqual(len(uploaded), 1)
        lines = [json.loads(line) for line in uploaded[0].read_text().splitlines()]
        self.assertEqual([line["action"] for line in lines], ["k8s.restart", "settings.audit_changed"])
        self.assertEqual(self.audit.ship_once(force=True)["reason"], "nothing new")
        with self.identity.tx() as conn:
            status = self.identity.audit_settings(conn)["s3Status"]
        self.assertEqual((status["lastShippedId"], status["shippedTotal"]), (lines[-1]["id"], 2))
        self.assertEqual(self.audit.test_s3({"bucket": "acme-audit", "prefix": "kubeman/audit", "region": "eu-central-1", "credentialId": credential})["object"],
                         "s3://acme-audit/kubeman/audit/_kubeman-write-test.json")
        with self.assertRaisesRegex(ValueError, "AccessDenied"):
            self.audit.test_s3({"bucket": "denied-bucket", "region": "eu-central-1", "credentialId": credential})
        with self.identity.tx() as conn:
            self.identity.update_audit_settings(conn, {"email": "admin@example.com"}, {"s3": {"bucket": "denied-bucket"}})
        self.audit.record("ann@example.com", "k8s.scale", "x")
        self.audit.flush()
        self.assertIn("AccessDenied", self.audit.ship_once(force=True)["error"])
        with self.identity.tx() as conn:
            self.assertIn("AccessDenied", self.identity.audit_settings(conn)["s3Status"]["lastError"])
