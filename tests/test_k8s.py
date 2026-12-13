"""Tests for the read-only cluster views behind the console tiles
(docker/kubeman_k8s.py), with kubectl replaced by tests/fixtures/fake_kubectl.py.

Run with:  python3 -m unittest discover -s tests -p "test_*.py"
"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FAKE_KUBECTL = ROOT / "tests" / "fixtures" / "fake_kubectl.py"
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "docker"))
from test_connections import STATIC_KEYS, load_module  # noqa: E402


def load_k8s(connections):
    sys.modules["kubeman_connections"] = connections
    spec = importlib.util.spec_from_file_location(f"k8s_{id(connections)}", ROOT / "docker" / "kubeman_k8s.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.CACHE_SECONDS = 0
    return module


class ClusterViewsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        FAKE_KUBECTL.chmod(0o755)
        for name in ("FAKE_KUBECTL_FORBID", "FAKE_KUBECTL_NO_METRICS"):
            os.environ.pop(name, None)
        self.km = load_module(Path(self.tmp.name) / "state", KUBEMAN_KUBECTL_BIN=str(FAKE_KUBECTL))
        self.km.upsert({"clusterName": "prod", "region": "eu-central-1", "credentials": STATIC_KEYS})
        self.k8s = load_k8s(self.km)

    def tearDown(self):
        sys.modules.pop("kubeman_connections", None)
        os.environ.pop("KUBEMAN_KUBECTL_BIN", None)
        self.tmp.cleanup()

    def test_overview_all_namespaces(self):
        view = self.k8s.overview("prod")
        self.assertEqual(view["namespaces"], ["default", "kube-system", "shop"])
        self.assertEqual(view["nodes"], {"total": 2, "ready": 1})
        self.assertEqual(view["summary"], {"pods": 6, "podsHealthy": 5, "workloads": 5, "workloadsHealthy": 4, "services": 6, "ingresses": 1})
        first = view["pods"][0]  # Unhealthy pods first, with kubectl's STATUS wording.
        self.assertEqual((first["name"], first["status"], first["ready"], first["restarts"]),
                         ("payments-api-6fb4d-x2kq9", "CrashLoopBackOff", "0/1", 7))
        self.assertEqual((first["ownerKind"], first["owner"]), ("Deployment", "payments-api"))  # through the ReplicaSet
        succeeded = next(p for p in view["pods"] if p["name"] == "migrate-29384")
        self.assertTrue(succeeded["healthy"])
        self.assertTrue(view["metrics"])
        self.assertEqual(next(p for p in view["pods"] if p["name"] == "redis-0")["cpuMillis"], 142)
        self.assertNotIn("labels", first)
        service = next(s for s in view["services"] if s["name"] == "payments")
        self.assertEqual(service["ports"], ["80→8080/TCP"])
        self.assertEqual(view["ingresses"][0]["backends"], ["orders", "payments"])

    def test_overview_insights(self):
        view = self.k8s.overview("prod")
        titles = [(i["level"], i["kind"], i["name"], i["title"]) for i in view["insights"]]
        self.assertEqual(titles[0][:3], ("error", "Node", "ip-10-0-5-88"))
        self.assertIn(("error", "Pod", "payments-api-6fb4d-x2kq9", "CrashLoopBackOff · last exit OOMKilled · 7 restarts"), titles)
        self.assertIn(("error", "Deployment", "payments-api", "0/1 ready"), titles)

    def test_flow_all_directions(self):
        flow = self.k8s.flow("prod", "shop")
        edges = {(e["from"], e["to"], e["kind"]) for e in flow["edges"]}
        self.assertEqual(flow["columns"], ["Entry", "Service", "Workload", "Depends on"])
        for edge in [
            ("Ingress/shop/public", "Service/shop/orders", "traffic"), ("Ingress/shop/public", "Service/shop/payments", "traffic"),
            ("LoadBalancer/shop/orders-public", "Service/shop/orders-public", "traffic"),
            ("Service/shop/orders-public", "Deployment/shop/orders-api", "traffic"),
            ("Service/shop/payments", "Deployment/shop/payments-api", "traffic"),
            ("Deployment/shop/payments-api", "RDS/payments-db", "uses"), ("Deployment/shop/payments-api", "SQS/payment-events", "uses"),
            ("Deployment/shop/payments-api", "ElastiCache/sessions", "uses"),  # from the ConfigMap it loads
            ("Deployment/shop/payments-api", "Service/shop/orders", "calls"),
            ("Deployment/shop/orders-api", "Service/shop/payments", "calls"),
            ("Deployment/shop/orders-api", "S3/shop-uploads", "uses"), ("Deployment/shop/orders-api", "External/api.stripe.com", "uses"),
            ("StatefulSet/shop/redis", "PVC/shop/data-redis-*", "storage"),
            ("CronJob/shop/nightly-report", "DynamoDB/reports", "uses"),
            ("Service/shop/legacy-db", "RDS/legacy", "uses"),
        ]:
            self.assertIn(edge, edges)
        nodes = {n["id"]: n for n in flow["nodes"]}
        self.assertNotIn("Job/shop/nightly-report-29000", nodes)  # runs of a CronJob fold into it
        payments = nodes["Deployment/shop/payments-api"]
        self.assertFalse(payments["healthy"])
        self.assertIn("IAM payments-irsa", payments["badges"])
        self.assertIn("1 secret ref", payments["badges"])
        self.assertIn("HPA 2–6", nodes["Deployment/shop/orders-api"]["badges"])
        self.assertEqual(nodes["PVC/shop/data-redis-*"]["detail"], "EBS · 10 GiB · gp3")
        self.assertEqual(nodes["LoadBalancer/shop/orders-public"]["badges"], ["NLB"])
        self.assertEqual(flow["dependencies"], ["DynamoDB", "ElastiCache", "External", "RDS", "S3", "SQS"])

    def test_flow_inbound_outbound_and_system_namespaces(self):
        inbound = self.k8s.flow("prod", "shop", "inbound")
        self.assertEqual({e["kind"] for e in inbound["edges"]}, {"traffic"})
        self.assertNotIn("RDS/payments-db", {n["id"] for n in inbound["nodes"]})
        outbound = self.k8s.flow("prod", "shop", "outbound")
        self.assertEqual(outbound["columns"], ["Workload", "Calls in-cluster", "AWS & external", "Storage"])
        ids = {n["id"]: n["column"] for n in outbound["nodes"]}
        self.assertEqual((ids["Deployment/shop/payments-api"], ids["Service/shop/orders"], ids["RDS/payments-db"], ids["PVC/shop/data-redis-*"]), (0, 1, 2, 3))
        self.assertNotIn("Ingress/shop/public", ids)
        everything = self.k8s.flow("prod")
        self.assertTrue(everything["hiddenSystem"])
        self.assertFalse(any(n["namespace"] == "kube-system" for n in everything["nodes"]))
        shown = self.k8s.flow("prod", "", "all", hide_system=False)
        self.assertTrue(any(n["namespace"] == "kube-system" for n in shown["nodes"]))

    def test_detail_of_a_failing_deployment(self):
        view = self.k8s.detail("prod", "shop", "Deployment", "payments-api")
        titles = [i["title"] for i in view["insights"]]
        self.assertEqual(view["insights"][0]["level"], "error")
        for expected in ("0 of 1 replicas ready", "Rollout is stuck", "app: image has no fixed tag",
                         "payments-api-6fb4d-x2kq9: app is crash-looping", "payments-api-6fb4d-x2kq9: app was killed for using too much memory",
                         "Single replica"):
            self.assertIn(expected, titles)
        self.assertEqual([p["name"] for p in view["pods"]], ["payments-api-6fb4d-x2kq9"])
        self.assertEqual(view["pods"][0]["containers"], ["app"])
        self.assertEqual([(r["revision"], r["current"]) for r in view["revisions"]], [(3, True), (2, False)])
        self.assertEqual(view["actions"], ["logs", "restart", "scale", "rollback"])
        facts = {f["label"]: f["value"] for f in view["facts"]}
        self.assertEqual(facts["AWS IAM role (IRSA)"], "arn:aws:iam::123456789012:role/payments-irsa")
        self.assertEqual(view["events"][0]["reason"], "BackOff")  # events of its pods too

    def test_detail_pod_service_pvc_and_validation(self):
        pod = self.k8s.detail("prod", "shop", "Pod", "payments-api-6fb4d-x2kq9")
        self.assertEqual(pod["owner"], {"kind": "Deployment", "name": "payments-api"})
        self.assertEqual(pod["containers"][0]["lastTermination"]["reason"], "OOMKilled")
        self.assertEqual(pod["actions"], ["logs", "exec", "delete"])
        orders = self.k8s.detail("prod", "shop", "Deployment", "orders-api")
        self.assertEqual(orders["hpa"]["max"], 6)
        self.assertIn("scaleNote", orders)
        self.assertNotIn("app: image has no fixed tag", [i["title"] for i in orders["insights"]])
        service = self.k8s.detail("prod", "shop", "Service", "payments")
        self.assertIn("No ready endpoints", [i["title"] for i in service["insights"]])
        pvc = self.k8s.detail("prod", "shop", "PersistentVolumeClaim", "scratch")
        self.assertEqual([i["title"] for i in pvc["insights"]], ["Claim is Pending", "Not mounted"])
        with self.assertRaisesRegex(ValueError, "no longer exists"):
            self.k8s.detail("prod", "shop", "Deployment", "gone")
        for args, message in [(("shop", "Secret", "x"), "Unsupported kind"), (("shop", "Pod", "A_b"), "Invalid name"), (("", "Pod", "a"), "namespace")]:
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, message):
                self.k8s.detail("prod", *args)

    def test_logs_and_manifest(self):
        logs = self.k8s.logs("prod", "shop", "payments-api-6fb4d-x2kq9", "app", tail=50)
        self.assertEqual(len(logs["text"].splitlines()), 50)
        self.assertIn("previous line", self.k8s.logs("prod", "shop", "payments-api-6fb4d-x2kq9", previous=True)["text"])
        with self.assertRaisesRegex(ValueError, "no previous run"):
            self.k8s.logs("prod", "shop", "redis-0", previous=True)
        self.assertIn("kind: Deployment", self.k8s.manifest("prod", "shop", "Deployment", "orders-api")["yaml"])

    def test_actions_are_run_and_logged(self):
        log = Path(self.tmp.name) / "kubectl.log"
        os.environ["FAKE_KUBECTL_LOG"] = str(log)
        try:
            self.k8s.act("prod", "shop", "Deployment", "orders-api", "restart", user="ann@example.com")
            self.k8s.act("prod", "shop", "Deployment", "orders-api", "scale", user="ann@example.com", replicas=3)
            self.k8s.act("prod", "shop", "Deployment", "payments-api", "rollback", user="ann@example.com", revision=2)
            self.k8s.act("prod", "shop", "Pod", "redis-0", "delete", user="bob@example.com")
            result = self.k8s.act("prod", "shop", "CronJob", "nightly-report", "run", user="bob@example.com")
            self.assertTrue(result["detail"].startswith("job=nightly-report-manual-"))
            for args, message in [(("Pod", "redis-0", "restart"), "Can't restart a Pod"), (("Deployment", "orders-api", "scale"), "number")]:
                with self.subTest(args=args), self.assertRaisesRegex(ValueError, message):
                    self.k8s.act("prod", "shop", *args)
            with self.assertRaisesRegex(ValueError, "between 0 and 100"):
                self.k8s.act("prod", "shop", "Deployment", "orders-api", "scale", replicas=500)
            os.environ["FAKE_KUBECTL_READONLY"] = "1"
            with self.assertRaisesRegex(ValueError, "needs write access"):
                self.k8s.act("prod", "shop", "Deployment", "orders-api", "restart", user="ann@example.com")
        finally:
            os.environ.pop("FAKE_KUBECTL_LOG", None)
            os.environ.pop("FAKE_KUBECTL_READONLY", None)
        commands = [line for line in log.read_text().splitlines()]
        self.assertEqual(json.loads(commands[0]), ["rollout", "restart", "deployments/orders-api", "-n", "shop"])
        self.assertEqual(json.loads(commands[1]), ["scale", "deployments/orders-api", "--replicas=3", "-n", "shop"])
        self.assertEqual(json.loads(commands[2]), ["rollout", "undo", "deployments/payments-api", "-n", "shop", "--to-revision=2"])
        self.assertEqual(json.loads(commands[3]), ["delete", "pod", "redis-0", "-n", "shop", "--wait=false"])
        history = self.k8s.history("prod", "shop", "Deployment", "orders-api")
        self.assertEqual([(h["action"], h["user"], h["ok"]) for h in history], [("restart", "ann@example.com", False), ("scale", "ann@example.com", True), ("restart", "ann@example.com", True)])
        self.assertEqual(self.k8s.detail("prod", "shop", "Deployment", "orders-api")["history"][0]["action"], "restart")

    def test_namespace_scope_and_validation(self):
        view = self.k8s.overview("prod", "kube-system")
        self.assertEqual({p["namespace"] for p in view["pods"]}, {"kube-system"})
        self.assertEqual(view["namespaces"], ["default", "kube-system", "shop"])  # still listed for the picker
        for bad in ("Shop", "../x", "a" * 64):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Invalid namespace"):
                self.k8s.overview("prod", bad)

    def test_events_newest_first(self):
        result = self.k8s.events("prod")
        self.assertEqual([e["reason"] for e in result["events"]], ["BackOff", "Pulled", "ScalingReplicaSet"])
        self.assertEqual(result["warnings"], 1)
        self.assertEqual(result["events"][0]["count"], 7)
        self.assertEqual(self.k8s.events("prod", "kube-system")["total"], 1)

    def test_partial_rbac_and_no_metrics(self):
        os.environ["FAKE_KUBECTL_FORBID"] = "nodes"
        os.environ["FAKE_KUBECTL_NO_METRICS"] = "1"
        view = self.k8s.overview("prod")
        self.assertEqual(view["nodes"], {"total": 0, "ready": 0})
        self.assertIn("nodes is forbidden", view["warnings"][0])
        self.assertFalse(view["metrics"])
        self.assertIsNone(view["pods"][0]["cpuMillis"])

    def test_service_routes(self):
        import http.client
        import threading
        from http.server import ThreadingHTTPServer
        sys.modules["kubeman_k8s"] = self.k8s
        # Modules another test imported are bound to that test's state.
        for name in ("kubeman_nodes", "kubeman_edit", "kubeman_awsdeps", "kubeman_audit"):
            sys.modules.pop(name, None)
        sys.path.insert(0, str(ROOT / "docker"))
        spec = importlib.util.spec_from_file_location("aws_service_k8s", ROOT / "docker" / "aws-discovery-api.py")
        svc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(svc)
        server = ThreadingHTTPServer(("127.0.0.1", 0), svc.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            def get(path):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
                conn.request("GET", path)
                response = conn.getresponse()
                body = response.read()
                conn.close()
                return response.status, body
            status, body = get("/k8s/overview?context=prod&namespace=shop")
            self.assertEqual(status, 200)
            self.assertIn(b"payments-api", body)
            self.assertEqual(get("/k8s/events?context=prod")[0], 200)
            self.assertEqual(get("/k8s/overview?context=prod&namespace=Bad")[0], 400)
            self.assertEqual(get("/k8s/overview?context=nope")[0], 400)
            status, body = get("/k8s/flow?context=prod&namespace=shop&direction=outbound")
            self.assertEqual(status, 200)
            self.assertIn(b"RDS/payments-db", body)
            self.assertEqual(get("/k8s/detail?context=prod&namespace=shop&kind=Pod&name=redis-0")[0], 200)
            self.assertEqual(get("/k8s/detail?context=prod&namespace=shop&kind=Secret&name=x")[0], 400)
            self.assertEqual(get("/k8s/logs?context=prod&namespace=shop&pod=redis-0&tail=5")[0], 200)
            self.assertEqual(get("/k8s/manifest?context=prod&namespace=shop&kind=Service&name=orders")[0], 200)
            self.assertEqual(get("/k8s/nothing?context=prod")[0], 404)
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
            body = json.dumps({"context": "prod", "namespace": "shop", "kind": "Deployment", "name": "orders-api", "action": "scale", "replicas": 2})
            conn.request("POST", "/k8s/action", body, {"X-KubeMan-Request": "1", "X-KubeMan-User": "ann@example.com", "Content-Type": "application/json"})
            response = conn.getresponse()
            self.assertEqual(response.status, 200, response.read())
            conn.close()
            self.assertEqual(self.k8s.history("prod")[0]["user"], "ann@example.com")
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
            conn.request("POST", "/k8s/action", json.dumps({**json.loads(body), "replicas": 500}),
                         {"X-KubeMan-Request": "1", "X-KubeMan-User": "ann@example.com", "Content-Type": "application/json"})
            self.assertEqual(conn.getresponse().status, 400)
            conn.close()
            audited = svc.audit_log.pending()[-2:]
            self.assertEqual([(e["actor"], e["action"], e["cluster"], e["outcome"], e["target"]) for e in audited],
                             [("ann@example.com", "k8s.scale", "prod", "ok", "shop/Deployment/orders-api"),
                              ("ann@example.com", "k8s.scale", "prod", "failed", "shop/Deployment/orders-api")])
            self.assertEqual(audited[0]["detail"], {"replicas": 2})
            self.assertIn("between 0 and 100", audited[1]["detail"]["error"])
            status, body = get("/k8s/nodes?context=prod")
            self.assertEqual(status, 200)
            self.assertIn(b"ip-10-0-4-21", body)
            self.assertEqual(get("/k8s/node?context=prod&name=ip-10-0-5-88")[0], 200)
        finally:
            server.shutdown()
            server.server_close()
            sys.modules.pop("kubeman_k8s", None)
            sys.path.remove(str(ROOT / "docker"))

    def test_unknown_context(self):
        with self.assertRaisesRegex(ValueError, "Get kubeconfig"):
            self.k8s.overview("staging")


if __name__ == "__main__":
    unittest.main()
