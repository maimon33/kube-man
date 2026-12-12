"""Tests for the read-only cluster views behind the console tiles
(docker/kubeman_k8s.py), with kubectl replaced by tests/fixtures/fake_kubectl.py.

Run with:  python3 -m unittest discover -s tests -p "test_*.py"
"""
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FAKE_KUBECTL = ROOT / "tests" / "fixtures" / "fake_kubectl.py"
sys.path.insert(0, str(ROOT / "tests"))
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
        self.assertEqual(view["summary"], {"pods": 6, "podsHealthy": 5, "workloads": 5, "workloadsHealthy": 4, "services": 4, "ingresses": 1})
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

    def test_flow_graph(self):
        flow = self.k8s.overview("prod", "shop")["flow"]
        edges = {(e["from"], e["to"]) for e in flow["edges"]}
        self.assertEqual(edges, {
            ("Ingress/shop/public", "Service/shop/orders"), ("Ingress/shop/public", "Service/shop/payments"),
            ("Service/shop/orders", "Deployment/shop/orders-api"), ("Service/shop/payments", "Deployment/shop/payments-api"),
            ("Service/shop/redis", "StatefulSet/shop/redis"),
        })
        payments = next(n for n in flow["nodes"] if n["id"] == "Deployment/shop/payments-api")
        self.assertEqual((payments["healthy"], payments["detail"]), (False, "0/1 ready"))
        self.assertFalse(flow["truncated"])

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
