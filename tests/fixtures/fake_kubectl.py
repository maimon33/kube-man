#!/usr/bin/env python3
"""Stand-in for kubectl used by tests/test_k8s.py and the local UI harness.

Supports what kubeman_k8s.py runs:
  --kubeconfig F --context C [--request-timeout T] get <kinds> (-A | -n NS) -o json
  ... get <kind> <name> -n NS -o json|yaml
  ... get --raw /version | /apis/metrics.k8s.io/v1beta1/[namespaces/NS/]pods
  ... logs POD -n NS [-c C] [--previous] --tail=N --timestamps
  ... rollout restart|undo, scale, delete pod, create job --from=cronjob/X
The context must exist in the kubeconfig. FAKE_KUBECTL_FORBID=nodes makes that
kind fail like an RBAC denial; FAKE_KUBECTL_NO_METRICS=1 hides metrics-server;
FAKE_KUBECTL_READONLY=1 refuses every change; FAKE_KUBECTL_LOG records changes.
"""
import json
import os
import sys

NOW = "2026-12-12T18:00:00Z"


def meta(name, namespace=None, labels=None, owner=None, created="2026-12-12T14:00:00Z"):
    item = {"name": name, "creationTimestamp": created, "resourceVersion": "1001", "uid": f"uid-{name}"}
    if namespace:
        item["namespace"] = namespace
    if labels:
        item["labels"] = labels
    if owner:
        item["ownerReferences"] = [{"kind": owner[0], "name": owner[1], "controller": True}]
    return item


def pod(name, namespace, labels, owner, ready=True, waiting=None, restarts=0, phase="Running", spec=None, last=None):
    state = {"waiting": {"reason": waiting, "message": "back-off 5m0s restarting failed container"}} if waiting else {"running": {"startedAt": "2026-12-12T15:00:00Z"}}
    status = {"name": "app", "ready": ready, "restartCount": restarts, "state": state, "image": (spec or APP)["containers"][0].get("image", "")}
    if last:
        status["lastState"] = {"terminated": {"reason": last, "exitCode": 137, "finishedAt": "2026-12-12T17:58:00Z"}}
    return {"kind": "Pod", "metadata": meta(name, namespace, labels, owner),
            "spec": {"nodeName": "ip-10-0-4-21", **(spec or APP)},
            "status": {"phase": phase, "podIP": "10.0.4.99", "qosClass": "Burstable", "containerStatuses": [status],
                       "conditions": [{"type": "PodScheduled", "status": "True"}]}}


def template(labels, spec):
    return {"metadata": {"labels": labels}, "spec": spec}


APP = {"containers": [{"name": "app", "image": "public.ecr.aws/nginx/nginx:1.27"}]}
PAYMENTS = {"serviceAccountName": "payments", "containers": [{
    "name": "app", "image": "123456789012.dkr.ecr.eu-central-1.amazonaws.com/payments:latest", "ports": [{"containerPort": 8080}],
    "env": [{"name": "DB_HOST", "value": "payments-db.cluster-abc123xyz.eu-central-1.rds.amazonaws.com"},
            {"name": "QUEUE_URL", "value": "https://sqs.eu-central-1.amazonaws.com/123456789012/payment-events"},
            {"name": "ORDERS_URL", "value": "http://orders/api"},
            {"name": "DB_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "payments-db", "key": "password"}}}],
    "envFrom": [{"configMapRef": {"name": "payments-config"}}]}]}
ORDERS = {"containers": [{
    "name": "app", "image": "123456789012.dkr.ecr.eu-central-1.amazonaws.com/orders:1.4.2", "ports": [{"containerPort": 80}],
    "readinessProbe": {"httpGet": {"path": "/healthz", "port": 80}},
    "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}, "limits": {"memory": "256Mi"}},
    "env": [{"name": "UPLOADS_BUCKET", "value": "shop-uploads"}, {"name": "PAYMENTS_HOST", "value": "payments.shop.svc.cluster.local"},
            {"name": "STRIPE_API", "value": "https://api.stripe.com/v1"}]}]}
REDIS = {"containers": [{"name": "app", "image": "redis:7.2", "resources": {"requests": {"cpu": "50m"}, "limits": {"memory": "1Gi"}}}],
         "volumes": []}
REPORT = {"restartPolicy": "Never", "containers": [{"name": "app", "image": "reports:2.0", "env": [
    {"name": "REPORTS_TABLE", "value": "arn:aws:dynamodb:eu-central-1:123456789012:table/reports"}]}]}


CLUSTER = [
    {"kind": "Namespace", "metadata": meta("default")},
    {"kind": "Namespace", "metadata": meta("kube-system")},
    {"kind": "Namespace", "metadata": meta("shop")},
    {"kind": "Node", "metadata": meta("ip-10-0-4-21", labels={
        "eks.amazonaws.com/nodegroup": "general", "eks.amazonaws.com/capacityType": "ON_DEMAND", "node.kubernetes.io/instance-type": "m6i.large",
        "topology.kubernetes.io/zone": "eu-central-1a", "topology.kubernetes.io/region": "eu-central-1"}),
     "spec": {"providerID": "aws:///eu-central-1a/i-0aaa1111bbbb2222c"},
     "status": {"conditions": [{"type": "Ready", "status": "True"}, {"type": "MemoryPressure", "status": "False"}, {"type": "DiskPressure", "status": "False"}],
                "allocatable": {"cpu": "1930m", "memory": "7134240Ki", "pods": "29", "ephemeral-storage": "76224326324"},
                "capacity": {"cpu": "2", "memory": "8018976Ki", "pods": "29"},
                "addresses": [{"type": "InternalIP", "address": "10.0.4.21"}],
                "nodeInfo": {"kubeletVersion": "v1.31.3-eks-abc", "osImage": "Amazon Linux 2023", "kernelVersion": "6.1.0", "containerRuntimeVersion": "containerd://1.7.22", "architecture": "amd64"},
                "images": [{"names": ["public.ecr.aws/nginx/nginx:1.27"], "sizeBytes": 70000000}]}},
    {"kind": "Node", "metadata": meta("ip-10-0-5-88", labels={
        "karpenter.sh/nodepool": "spot-pool", "karpenter.sh/capacity-type": "spot", "node.kubernetes.io/instance-type": "c7g.xlarge",
        "topology.kubernetes.io/zone": "eu-central-1b"}),
     "spec": {"providerID": "aws:///eu-central-1b/i-0ccc3333dddd4444e", "unschedulable": True,
              "taints": [{"key": "node.kubernetes.io/unschedulable", "effect": "NoSchedule"}]},
     "status": {"conditions": [{"type": "Ready", "status": "False", "message": "Kubelet stopped posting node status."}],
                "allocatable": {"cpu": "3920m", "memory": "7500Mi", "pods": "58"}, "capacity": {"cpu": "4", "memory": "8Gi", "pods": "58"},
                "nodeInfo": {"kubeletVersion": "v1.29.8-eks-abc", "architecture": "arm64"}}},
    {"kind": "ReplicaSet", "metadata": {**meta("payments-api-6fb4d", "shop", owner=("Deployment", "payments-api")), "annotations": {"deployment.kubernetes.io/revision": "3"}},
     "spec": {"template": template({"app": "payments"}, PAYMENTS)}, "status": {"replicas": 1}},
    {"kind": "ReplicaSet", "metadata": meta("orders-api-79cc8", "shop", owner=("Deployment", "orders-api"))},
    {"kind": "ReplicaSet", "metadata": meta("coredns-6b95", "kube-system", owner=("Deployment", "coredns"))},
    pod("payments-api-6fb4d-x2kq9", "shop", {"app": "payments"}, ("ReplicaSet", "payments-api-6fb4d"), ready=False, waiting="CrashLoopBackOff", restarts=7, spec=PAYMENTS, last="OOMKilled"),
    pod("orders-api-79cc8-mm2lp", "shop", {"app": "orders"}, ("ReplicaSet", "orders-api-79cc8"), spec=ORDERS),
    pod("orders-api-79cc8-q8zt4", "shop", {"app": "orders"}, ("ReplicaSet", "orders-api-79cc8"), spec=ORDERS),
    pod("redis-0", "shop", {"app": "redis"}, ("StatefulSet", "redis"), spec={**REDIS, "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "data-redis-0"}}]}),
    pod("migrate-29384", "shop", {"job": "migrate"}, ("Job", "migrate"), ready=False, phase="Succeeded"),
    pod("coredns-6b95-8xk2p", "kube-system", {"k8s-app": "kube-dns"}, ("ReplicaSet", "coredns-6b95")),
    {"kind": "Deployment", "metadata": {**meta("payments-api", "shop"), "annotations": {"deployment.kubernetes.io/revision": "3"}},
     "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "payments"}}, "strategy": {"type": "RollingUpdate"}, "template": template({"app": "payments"}, PAYMENTS)},
     "status": {"readyReplicas": 0, "updatedReplicas": 1, "availableReplicas": 0,
                "conditions": [{"type": "Progressing", "status": "False", "reason": "ProgressDeadlineExceeded", "message": "ReplicaSet \"payments-api-6fb4d\" has timed out progressing."}]}},
    {"kind": "Deployment", "metadata": meta("orders-api", "shop"), "spec": {"replicas": 2, "selector": {"matchLabels": {"app": "orders"}}, "template": template({"app": "orders"}, ORDERS)},
     "status": {"readyReplicas": 2, "updatedReplicas": 2, "availableReplicas": 2}},
    {"kind": "Deployment", "metadata": meta("coredns", "kube-system"), "spec": {"replicas": 1, "template": template({"k8s-app": "kube-dns"}, APP)}, "status": {"readyReplicas": 1}},
    {"kind": "StatefulSet", "metadata": meta("redis", "shop"), "spec": {"replicas": 1, "template": template({"app": "redis"}, REDIS),
     "volumeClaimTemplates": [{"metadata": {"name": "data"}, "spec": {"resources": {"requests": {"storage": "10Gi"}}}}]}, "status": {"readyReplicas": 1}},
    {"kind": "DaemonSet", "metadata": meta("aws-node", "kube-system"), "spec": {"template": template({"k8s-app": "aws-node"}, APP)}, "status": {"desiredNumberScheduled": 2, "numberReady": 2}},
    {"kind": "ReplicaSet", "metadata": {**meta("payments-api-5d7f9", "shop", owner=("Deployment", "payments-api")), "annotations": {"deployment.kubernetes.io/revision": "2"}},
     "spec": {"template": template({"app": "payments"}, {"containers": [{"name": "app", "image": "payments:1.9.0"}]})}, "status": {"replicas": 0}},
    {"kind": "CronJob", "metadata": meta("nightly-report", "shop"), "spec": {"schedule": "0 2 * * *", "jobTemplate": {"spec": {"template": template({"job": "report"}, REPORT)}}},
     "status": {"lastScheduleTime": "2026-12-12T02:00:00Z"}},
    {"kind": "Job", "metadata": meta("nightly-report-29000", "shop", owner=("CronJob", "nightly-report")), "spec": {"template": template({"job": "report"}, REPORT)}, "status": {"succeeded": 1}},
    {"kind": "Job", "metadata": meta("migrate", "shop"), "spec": {"template": template({"job": "migrate"}, APP)}, "status": {"succeeded": 1}},
    {"kind": "ConfigMap", "metadata": meta("payments-config", "shop"), "data": {"REDIS_URL": "rediss://master.sessions.abc123.euc1.cache.amazonaws.com:6379", "LOG_LEVEL": "info"}},
    {"kind": "ServiceAccount", "metadata": {**meta("payments", "shop"), "annotations": {"eks.amazonaws.com/role-arn": "arn:aws:iam::123456789012:role/payments-irsa"}}},
    {"kind": "PersistentVolumeClaim", "metadata": {**meta("data-redis-0", "shop"), "annotations": {"volume.kubernetes.io/storage-provisioner": "ebs.csi.aws.com"}},
     "spec": {"storageClassName": "gp3", "accessModes": ["ReadWriteOnce"], "volumeName": "pvc-123"}, "status": {"phase": "Bound", "capacity": {"storage": "10Gi"}}},
    {"kind": "PersistentVolumeClaim", "metadata": meta("scratch", "shop"), "spec": {"storageClassName": "gp3", "resources": {"requests": {"storage": "5Gi"}}}, "status": {"phase": "Pending"}},
    {"kind": "HorizontalPodAutoscaler", "metadata": meta("orders-api", "shop"), "spec": {"minReplicas": 2, "maxReplicas": 6, "scaleTargetRef": {"kind": "Deployment", "name": "orders-api"}},
     "status": {"currentReplicas": 2, "desiredReplicas": 2}},
    {"kind": "Service", "metadata": meta("payments", "shop"), "spec": {"type": "ClusterIP", "clusterIP": "172.20.1.10", "selector": {"app": "payments"}, "ports": [{"port": 80, "targetPort": 8080, "protocol": "TCP"}]}},
    {"kind": "Service", "metadata": meta("orders", "shop"), "spec": {"type": "ClusterIP", "clusterIP": "172.20.1.11", "selector": {"app": "orders"}, "ports": [{"port": 80, "targetPort": 80, "protocol": "TCP"}]}},
    {"kind": "Service", "metadata": meta("redis", "shop"), "spec": {"type": "ClusterIP", "clusterIP": "None", "selector": {"app": "redis"}, "ports": [{"port": 6379, "protocol": "TCP"}]}},
    {"kind": "Service", "metadata": {**meta("orders-public", "shop"), "annotations": {"service.beta.kubernetes.io/aws-load-balancer-type": "external", "service.beta.kubernetes.io/aws-load-balancer-nlb-target-type": "ip"}},
     "spec": {"type": "LoadBalancer", "selector": {"app": "orders"}, "ports": [{"port": 443, "targetPort": 80, "protocol": "TCP"}]},
     "status": {"loadBalancer": {"ingress": [{"hostname": "k8s-shop-orders-abc.elb.eu-central-1.amazonaws.com"}]}}},
    {"kind": "Service", "metadata": meta("legacy-db", "shop"), "spec": {"type": "ExternalName", "externalName": "legacy.c9abc.eu-central-1.rds.amazonaws.com"}},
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
         "statefulsets": "StatefulSet", "daemonsets": "DaemonSet", "services": "Service", "ingresses": "Ingress", "events": "Event",
         "jobs": "Job", "cronjobs": "CronJob", "configmaps": "ConfigMap", "serviceaccounts": "ServiceAccount",
         "persistentvolumeclaims": "PersistentVolumeClaim", "horizontalpodautoscalers": "HorizontalPodAutoscaler", "node": "Node"}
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
        if path == "/apis/metrics.k8s.io/v1beta1/nodes" and not os.environ.get("FAKE_KUBECTL_NO_METRICS"):
            print(json.dumps({"items": [{"metadata": {"name": "ip-10-0-4-21"}, "usage": {"cpu": "850m", "memory": "3Gi"}}]}))
            return 0
        if path.startswith("/api/v1/nodes/") and path.endswith("/proxy/stats/summary"):
            node = path.split("/")[4]
            if node != "ip-10-0-4-21":
                print("Error from server (ServiceUnavailable): the server is currently unable to handle the request", file=sys.stderr)
                return 1
            counter_file = os.environ.get("FAKE_KUBECTL_NET")
            step = 0
            if counter_file:
                step = int(open(counter_file).read()) if os.path.exists(counter_file) else 0
                open(counter_file, "w").write(str(step + 1))
            print(json.dumps({"node": {"nodeName": node, "cpu": {"usageNanoCores": 850000000}, "memory": {"workingSetBytes": 3221225472, "availableBytes": 4000000000},
                                       "network": {"interfaces": [{"name": "eth0", "rxBytes": 1000000 + step * 5000000, "txBytes": 500000 + step * 1000000}]},
                                       "fs": {"capacityBytes": 85899345920, "usedBytes": 77309411328, "availableBytes": 8589934592, "inodes": 5000000, "inodesFree": 4000000},
                                       "runtime": {"imageFs": {"capacityBytes": 85899345920, "usedBytes": 30000000000}},
                                       "rlimit": {"maxpid": 4194304, "curproc": 412}}, "pods": []}))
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
    verb = next((arg for arg in args if arg in ("get", "logs", "rollout", "scale", "delete", "create", "cordon", "uncordon", "drain", "replace")), "get")
    if verb != "get":
        return change(args, verb)
    rest = args[args.index("get") + 1:]
    kinds = [KINDS[name] for name in rest[0].split(",")]
    if len(rest) > 1 and not rest[1].startswith("-"):  # get <kind> <name>
        found = [item for item in CLUSTER if item["kind"] == kinds[0] and item["metadata"]["name"] == rest[1]
                 and item["metadata"].get("namespace") == option(rest, "-n")]
        if not found:
            print(f'Error from server (NotFound): {rest[0]} "{rest[1]}" not found', file=sys.stderr)
            return 1
        if option(rest, "-o") == "yaml":
            print(f"apiVersion: v1\nkind: {kinds[0]}\nmetadata:\n  name: {rest[1]}\n  namespace: {option(rest, '-n')}\n")
        else:
            print(json.dumps(found[0]))
        return 0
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


def change(args, verb):
    log = os.environ.get("FAKE_KUBECTL_LOG")
    rest = args[args.index(verb):]
    if verb == "logs":
        name, namespace = rest[1], option(rest, "-n")
        target = next((item for item in CLUSTER if item["kind"] == "Pod" and item["metadata"]["name"] == name
                       and item["metadata"]["namespace"] == namespace), None)
        if not target:
            print(f'Error from server (NotFound): pods "{name}" not found', file=sys.stderr)
            return 1
        if "--previous" in rest and not target["status"]["containerStatuses"][0].get("restartCount"):
            print(f'Error from server (BadRequest): previous terminated container "app" in pod "{name}" not found', file=sys.stderr)
            return 1
        tail = int(next(arg.split("=")[1] for arg in rest if arg.startswith("--tail=")))
        lines = [f"2026-12-12T17:{i // 60:02d}:{i % 60:02d}Z {'previous ' if '--previous' in rest else ''}line {i}" for i in range(500)]
        print("\n".join(lines[-tail:]))
        return 0
    if verb == "replace":
        obj = json.loads(sys.stdin.read())
        meta_in = obj.get("metadata") or {}
        live = next((item for item in CLUSTER if item["kind"] == obj.get("kind") and item["metadata"]["name"] == meta_in.get("name")
                     and item["metadata"].get("namespace") == meta_in.get("namespace")), None)
        if not live:
            print(f'Error from server (NotFound): "{meta_in.get("name")}" not found', file=sys.stderr)
            return 1
        if meta_in.get("resourceVersion") and meta_in["resourceVersion"] != live["metadata"]["resourceVersion"]:
            print(f'Error from server (Conflict): Operation cannot be fulfilled on {obj["kind"].lower()}s "{meta_in["name"]}": the object has been modified; please apply your changes to the latest version and try again', file=sys.stderr)
            return 1
        if (obj.get("spec") or {}).get("replicas") == -1:
            print(f'The {obj["kind"]} "{meta_in["name"]}" is invalid: spec.replicas: Invalid value: -1: must be greater than or equal to 0', file=sys.stderr)
            return 1
        if os.environ.get("FAKE_KUBECTL_READONLY"):
            print(f'Error from server (Forbidden): {obj["kind"].lower()}s.apps "{meta_in["name"]}" is forbidden: User "kubeman" cannot update resource', file=sys.stderr)
            return 1
        result = json.loads(json.dumps(obj))
        result["metadata"] = {**live["metadata"], **meta_in, "resourceVersion": "1001" if "--dry-run=server" in rest else "1002",
                              "managedFields": [{"manager": "kubectl"}]}
        result["status"] = live.get("status", {})
        if "--dry-run=server" not in rest and log:
            with open(log, "a") as handle:
                handle.write(json.dumps(["replace", obj["kind"], meta_in["name"]]) + "\n")
        print(json.dumps(result))
        return 0
    if os.environ.get("FAKE_KUBECTL_READONLY"):
        print(f'Error from server (Forbidden): deployments.apps "x" is forbidden: User "kubeman" cannot patch resource', file=sys.stderr)
        return 1
    if log:
        with open(log, "a") as handle:
            handle.write(json.dumps(rest) + "\n")
    if verb == "drain" and os.environ.get("FAKE_KUBECTL_PDB"):
        print(f"node/{rest[1]} cordoned", flush=True)
        print('error when evicting pods/"orders-api-79cc8-mm2lp" -n "shop" (will retry after 5s): Cannot evict pod as it would violate the pod\'s disruption budget.', file=sys.stderr)
        return 1
    messages = {"rollout": lambda: f"{rest[2]} {'restarted' if rest[1] == 'restart' else 'rolled back'}", "scale": lambda: f"{rest[1]} scaled",
                "delete": lambda: f'pod "{rest[2]}" deleted', "create": lambda: f"job.batch/{rest[2]} created",
                "cordon": lambda: f"node/{rest[1]} cordoned", "uncordon": lambda: f"node/{rest[1]} uncordoned", "drain": lambda: f"node/{rest[1]} drained"}
    print(messages[verb]())
    return 0


if __name__ == "__main__":
    sys.exit(main())
