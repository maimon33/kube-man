#!/usr/bin/env python3
"""Stand-in for kubectl used by tests/test_k8s.py and the local UI harness.

Supports what kubeman_k8s.py runs:
  --kubeconfig F --context C [--request-timeout T] get <kinds> (-A | -n NS) -o json
  ... get --raw /version | /apis/metrics.k8s.io/v1beta1/[namespaces/NS/]pods
The context must exist in the kubeconfig. FAKE_KUBECTL_FORBID=nodes makes that
kind fail like an RBAC denial; FAKE_KUBECTL_NO_METRICS=1 hides metrics-server.
"""
import json
import os
import sys

NOW = "2026-12-12T18:00:00Z"


def meta(name, namespace=None, labels=None, owner=None, created="2026-12-12T14:00:00Z"):
    item = {"name": name, "creationTimestamp": created}
    if namespace:
        item["namespace"] = namespace
    if labels:
        item["labels"] = labels
    if owner:
        item["ownerReferences"] = [{"kind": owner[0], "name": owner[1], "controller": True}]
    return item


def pod(name, namespace, labels, owner, ready=True, waiting=None, restarts=0, phase="Running"):
    state = {"waiting": {"reason": waiting}} if waiting else {"running": {}}
    return {"kind": "Pod", "metadata": meta(name, namespace, labels, owner),
            "spec": {"nodeName": "ip-10-0-4-21", "containers": [{"name": "app"}]},
            "status": {"phase": phase, "containerStatuses": [{"name": "app", "ready": ready, "restartCount": restarts, "state": state}]}}


CLUSTER = [
    {"kind": "Namespace", "metadata": meta("default")},
    {"kind": "Namespace", "metadata": meta("kube-system")},
    {"kind": "Namespace", "metadata": meta("shop")},
    {"kind": "Node", "metadata": meta("ip-10-0-4-21"), "status": {"conditions": [{"type": "Ready", "status": "True"}]}},
    {"kind": "Node", "metadata": meta("ip-10-0-5-88"), "status": {"conditions": [{"type": "Ready", "status": "False"}]}},
    {"kind": "ReplicaSet", "metadata": meta("payments-api-6fb4d", "shop", owner=("Deployment", "payments-api"))},
    {"kind": "ReplicaSet", "metadata": meta("orders-api-79cc8", "shop", owner=("Deployment", "orders-api"))},
    {"kind": "ReplicaSet", "metadata": meta("coredns-6b95", "kube-system", owner=("Deployment", "coredns"))},
    pod("payments-api-6fb4d-x2kq9", "shop", {"app": "payments"}, ("ReplicaSet", "payments-api-6fb4d"), ready=False, waiting="CrashLoopBackOff", restarts=7),
    pod("orders-api-79cc8-mm2lp", "shop", {"app": "orders"}, ("ReplicaSet", "orders-api-79cc8")),
    pod("orders-api-79cc8-q8zt4", "shop", {"app": "orders"}, ("ReplicaSet", "orders-api-79cc8")),
    pod("redis-0", "shop", {"app": "redis"}, ("StatefulSet", "redis")),
    pod("migrate-29384", "shop", {"job": "migrate"}, ("Job", "migrate"), ready=False, phase="Succeeded"),
    pod("coredns-6b95-8xk2p", "kube-system", {"k8s-app": "kube-dns"}, ("ReplicaSet", "coredns-6b95")),
    {"kind": "Deployment", "metadata": meta("payments-api", "shop"), "spec": {"replicas": 1}, "status": {"readyReplicas": 0}},
    {"kind": "Deployment", "metadata": meta("orders-api", "shop"), "spec": {"replicas": 2}, "status": {"readyReplicas": 2}},
    {"kind": "Deployment", "metadata": meta("coredns", "kube-system"), "spec": {"replicas": 1}, "status": {"readyReplicas": 1}},
    {"kind": "StatefulSet", "metadata": meta("redis", "shop"), "spec": {"replicas": 1}, "status": {"readyReplicas": 1}},
    {"kind": "DaemonSet", "metadata": meta("aws-node", "kube-system"), "spec": {}, "status": {"desiredNumberScheduled": 2, "numberReady": 2}},
    {"kind": "Service", "metadata": meta("payments", "shop"), "spec": {"type": "ClusterIP", "clusterIP": "172.20.1.10", "selector": {"app": "payments"}, "ports": [{"port": 80, "targetPort": 8080, "protocol": "TCP"}]}},
    {"kind": "Service", "metadata": meta("orders", "shop"), "spec": {"type": "ClusterIP", "clusterIP": "172.20.1.11", "selector": {"app": "orders"}, "ports": [{"port": 80, "targetPort": 80, "protocol": "TCP"}]}},
    {"kind": "Service", "metadata": meta("redis", "shop"), "spec": {"type": "ClusterIP", "clusterIP": "None", "selector": {"app": "redis"}, "ports": [{"port": 6379, "protocol": "TCP"}]}},
    {"kind": "Service", "metadata": meta("kube-dns", "kube-system"), "spec": {"type": "ClusterIP", "clusterIP": "172.20.0.10", "selector": {"k8s-app": "kube-dns"}, "ports": [{"port": 53, "protocol": "UDP"}]}},
    {"kind": "Ingress", "metadata": meta("public", "shop"), "spec": {"ingressClassName": "alb", "rules": [
        {"host": "shop.example.com", "http": {"paths": [{"path": "/pay", "backend": {"service": {"name": "payments"}}},
                                                        {"path": "/", "backend": {"service": {"name": "orders"}}}]}}]},
     "status": {"loadBalancer": {"ingress": [{"hostname": "k8s-shop-123.elb.amazonaws.com"}]}}},
    {"kind": "Event", "metadata": meta("e1", "shop"), "type": "Warning", "reason": "BackOff", "message": "Back-off restarting failed container app",
     "involvedObject": {"kind": "Pod", "name": "payments-api-6fb4d-x2kq9"}, "count": 7, "lastTimestamp": "2026-12-12T17:59:00Z"},
    {"kind": "Event", "metadata": meta("e2", "shop"), "type": "Normal", "reason": "ScalingReplicaSet", "message": "Scaled up replica set orders-api-79cc8 to 2",
     "involvedObject": {"kind": "Deployment", "name": "orders-api"}, "count": 1, "lastTimestamp": "2026-12-12T17:40:00Z"},
    {"kind": "Event", "metadata": meta("e3", "kube-system"), "type": "Normal", "reason": "Pulled", "message": "Successfully pulled image",
     "involvedObject": {"kind": "Pod", "name": "coredns-6b95-8xk2p"}, "eventTime": "2026-12-12T17:50:00.000000Z"},
]
KINDS = {"namespaces": "Namespace", "nodes": "Node", "pods": "Pod", "replicasets": "ReplicaSet", "deployments": "Deployment",
         "statefulsets": "StatefulSet", "daemonsets": "DaemonSet", "services": "Service", "ingresses": "Ingress", "events": "Event"}
CLUSTER_SCOPED = {"Namespace", "Node"}


def option(args, name):
    return args[args.index(name) + 1] if name in args else None


def main():
    args = sys.argv[1:]
    kubeconfig, context = option(args, "--kubeconfig"), option(args, "--context")
    try:
        contexts = [c["name"] for c in json.load(open(kubeconfig)).get("contexts", [])]
    except (OSError, ValueError, TypeError):
        contexts = []
    if context not in contexts:
        print(f'error: context "{context}" does not exist', file=sys.stderr)
        return 1
    flag = os.environ.get("FAKE_KUBECTL_UNAUTHORIZED_FILE")
    if os.environ.get("FAKE_KUBECTL_UNAUTHORIZED") or (flag and os.path.exists(flag)):
        print("error: You must be logged in to the server (Unauthorized)", file=sys.stderr)
        return 1
    if "--raw" in args:
        path = option(args, "--raw")
        if path == "/version":
            print(json.dumps({"major": "1", "minor": "31", "gitVersion": "v1.31.4-eks-test", "platform": "linux/amd64"}))
            return 0
        if path.startswith("/apis/metrics.k8s.io/") and not os.environ.get("FAKE_KUBECTL_NO_METRICS"):
            namespace = path.split("/namespaces/")[1].split("/")[0] if "/namespaces/" in path else None
            items = [{"metadata": {"name": p["metadata"]["name"], "namespace": p["metadata"]["namespace"]},
                      "containers": [{"usage": {"cpu": "142000000n", "memory": "64Mi"}}]}
                     for p in CLUSTER if p["kind"] == "Pod" and p["status"]["phase"] == "Running"
                     and (namespace is None or p["metadata"]["namespace"] == namespace)]
            print(json.dumps({"kind": "PodMetricsList", "items": items}))
            return 0
        print("Error from server (NotFound): the server could not find the requested resource", file=sys.stderr)
        return 1
    rest = args[args.index("get") + 1:]
    kinds = [KINDS[name] for name in rest[0].split(",")]
    namespace = option(rest, "-n")
    forbidden = set(filter(None, os.environ.get("FAKE_KUBECTL_FORBID", "").split(",")))
    items, errors = [], []
    for kind in kinds:
        plural = next(key for key, value in KINDS.items() if value == kind)
        if plural in forbidden:
            errors.append(f'Error from server (Forbidden): {plural} is forbidden: User "kubeman" cannot list resource "{plural}"')
            continue
        items += [item for item in CLUSTER if item["kind"] == kind
                  and (kind in CLUSTER_SCOPED or namespace is None or item["metadata"].get("namespace") == namespace)]
    print(json.dumps({"apiVersion": "v1", "kind": "List", "items": items}))
    for error in errors:
        print(error, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
