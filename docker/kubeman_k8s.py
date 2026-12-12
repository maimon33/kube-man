"""Read-only Kubernetes views for the console tiles, per cluster connection.

Used by the kubeman-aws service (docker/aws-discovery-api.py). Every call runs
kubectl against the managed kubeconfig (one context per connection, see
kubeman_connections.py), so it authenticates with the connection's IAM identity
and goes through its SSM/SSH tunnel exactly like the terminal does.

  overview(context, namespace)  pods, workloads, services, ingresses, nodes,
                                namespaces, CPU/memory (if metrics-server), flow graph
  events(context, namespace)    newest events first

Results are cached for a few seconds per (context, namespace), so several open
consoles polling the same cluster cost one kubectl run.
"""
import json
import re
import subprocess
import threading
import time
from datetime import datetime, timezone

import kubeman_connections as connections

NAMESPACE_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
CACHE_SECONDS = 5
MAX_PODS = 500
MAX_EVENTS = 200
MAX_FLOW_NODES = 60
OVERVIEW_KINDS = "namespaces,nodes,pods,replicasets,deployments,statefulsets,daemonsets,services,ingresses"

_cache = {}
_cache_lock = threading.Lock()


TUNNELS = None  # Set by the service: the TunnelManager, to explain tunnel failures.
_diagnosis = {}


class ClusterError(ValueError):
    """Reported to the console as a 400 with a readable message, plus `details`
    (code, credentialId, …) so the console can offer the right fix."""

    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


def _connection(context):
    if not any(item["context"] == context for item in connections.load_connections()):
        raise ClusterError("No kubeconfig for this cluster yet. Use “Get kubeconfig” in Administration.")


def _namespace(value):
    value = (value or "").strip()
    if value in ("", "all", "*"):
        return ""
    if len(value) > 63 or not NAMESPACE_RE.match(value):
        raise ClusterError("Invalid namespace")
    return value


def kubectl(context, *args, timeout=25):
    command = [connections.KUBECTL_BIN, "--kubeconfig", str(connections.KUBECONFIG_FILE), "--context", context,
               "--request-timeout", f"{max(5, timeout - 5)}s", *args]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=connections.base_env())
    except subprocess.TimeoutExpired:
        raise _explain(context, "Timed out waiting for the Kubernetes API", timed_out=True) from None
    return result.returncode, result.stdout, result.stderr


def _identity_problem(context):
    """connections.diagnose_identity, remembered for 30 s (it calls STS)."""
    hit = _diagnosis.get(context)
    if hit and time.monotonic() - hit[0] < 30:
        return hit[1]
    result = connections.diagnose_identity(context)
    _diagnosis[context] = (time.monotonic(), result)
    return result


def _explain(context, message, timed_out=False):
    """Turn a kubectl failure into the cause a person can act on."""
    record = next((item for item in connections.load_connections() if item["context"] == context), {})
    mode = record.get("tunnel", {}).get("mode", "none")
    tunnel = TUNNELS.status(context) if TUNNELS is not None and mode != "none" else None
    auth_failed = any(marker in message for marker in ("Unauthorized", "(401)", "getting credentials", "exec: executable", "provide credentials"))
    if auth_failed or connections.classify_aws_error(message) or (tunnel and tunnel.get("credentials")):
        code, aws_message, credset = _identity_problem(context)
        if code.startswith("credentials_"):
            who = f"The saved AWS credentials “{credset['name']}”" if credset else "The AWS credentials for this cluster"
            state = "have expired" if code == "credentials_expired" else "were rejected by AWS"
            return ClusterError(f"{who} {state}. Paste fresh ones to continue.", code=code,
                                credentialId=credset["id"] if credset else "", credentialName=credset["name"] if credset else "",
                                awsMessage=aws_message)
        if auth_failed:
            arn = record.get("identityArn", "")
            who = f" ({arn.split(':', 5)[-1]})" if arn else ""
            return ClusterError(f"Signed in to AWS{who}, but the cluster does not map this identity: it has no EKS "
                                "access entry and no aws-auth entry (401).", code="unauthorized", identityArn=arn)
    if "Forbidden" in message or "is forbidden" in message or "cannot list resource" in message:
        return ClusterError("Signed in, but this identity may not read these objects. Give it an access policy "
                            f"(for example AmazonEKSViewPolicy, cluster-wide). {message}", code="forbidden",
                            identityArn=record.get("identityArn", ""))
    if tunnel and tunnel.get("state") != "up":
        detail = f": {tunnel['message']}" if tunnel.get("message") else ""
        return ClusterError(f"The {mode.upper()} tunnel is {tunnel.get('state')}{detail}", code="tunnel_down")
    if timed_out or "Client.Timeout" in message or "i/o timeout" in message:
        return ClusterError(message if timed_out else f"No answer from the Kubernetes API: {message}", code="timeout")
    if "connection refused" in message or "EOF" in message or "connection reset" in message:
        hint = " The tunnel is up, so the bastion probably cannot reach the API endpoint on 443." if mode != "none" else ""
        return ClusterError(f"Could not reach the Kubernetes API.{hint} {message}", code="unreachable")
    return ClusterError(message, code="kubectl")


def _error_line(stderr):
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return lines[-1] if lines else "kubectl failed"


def _get_list(context, kinds, namespace):
    """kubectl get <kinds> -o json. Kinds the identity may not list are reported
    as warnings, as long as some data came back."""
    scope = ["-n", namespace] if namespace else ["-A"]
    code, out, err = kubectl(context, "get", kinds, *scope, "-o", "json")
    items, warnings = [], []
    if out.strip():
        try:
            items = json.loads(out).get("items", [])
        except json.JSONDecodeError:
            items = []
    if code:
        if not items:
            raise _explain(context, _error_line(err))
        warnings = [line.strip() for line in err.splitlines() if line.strip().lower().startswith("error")][:5]
    return items, warnings


def _cached(key, compute):
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
    value = compute()
    with _cache_lock:
        _cache[key] = (time.monotonic(), value)
    return value


# ---------------------------------------------------------------- shaping ---

def _meta(item):
    meta = item.get("metadata", {})
    return meta.get("name", ""), meta.get("namespace", ""), meta.get("creationTimestamp", "")


def _owner(item):
    owners = item.get("metadata", {}).get("ownerReferences") or []
    controller = next((owner for owner in owners if owner.get("controller")), owners[0] if owners else None)
    return (controller.get("kind", ""), controller.get("name", "")) if controller else ("", "")


def _pod(item, replicaset_owner, usage):
    name, namespace, created = _meta(item)
    status = item.get("status", {})
    containers = status.get("containerStatuses") or []
    ready = sum(1 for container in containers if container.get("ready"))
    total = len(item.get("spec", {}).get("containers") or containers)
    restarts = sum(container.get("restartCount", 0) for container in containers)
    reason = status.get("reason", "")
    for container in containers:  # Like kubectl's STATUS column: a waiting/terminated reason wins.
        state = container.get("state", {})
        waiting = state.get("waiting") or {}
        terminated = state.get("terminated") or {}
        if waiting.get("reason"):
            reason = waiting["reason"]
            break
        if terminated.get("reason") and status.get("phase") != "Succeeded":
            reason = terminated["reason"]
    if item.get("metadata", {}).get("deletionTimestamp"):
        reason = "Terminating"
    kind, owner = _owner(item)
    if kind == "ReplicaSet" and (namespace, owner) in replicaset_owner:
        kind, owner = replicaset_owner[(namespace, owner)]
    phase = status.get("phase", "Unknown")
    cpu, memory = usage.get((namespace, name), (None, None))
    return {
        "name": name, "namespace": namespace, "createdAt": created, "phase": phase,
        "status": reason or phase, "ready": f"{ready}/{total}", "restarts": restarts,
        "node": item.get("spec", {}).get("nodeName", ""), "ownerKind": kind, "owner": owner,
        "healthy": phase == "Succeeded" or (phase == "Running" and ready == total and not reason),
        "cpuMillis": cpu, "memoryBytes": memory, "labels": item.get("metadata", {}).get("labels") or {},
    }


def _workload(item):
    name, namespace, created = _meta(item)
    kind = item.get("kind", "")
    spec, status = item.get("spec", {}), item.get("status", {})
    if kind == "DaemonSet":
        desired, ready = status.get("desiredNumberScheduled", 0), status.get("numberReady", 0)
    else:
        desired, ready = spec.get("replicas", 1), status.get("readyReplicas", 0)
    return {"kind": kind, "name": name, "namespace": namespace, "createdAt": created,
            "desired": desired, "ready": ready, "healthy": ready >= desired}


def _service(item):
    name, namespace, created = _meta(item)
    spec = item.get("spec", {})
    ports = [f"{port.get('port')}{'→' + str(port.get('targetPort')) if port.get('targetPort') not in (None, port.get('port')) else ''}/{port.get('protocol', 'TCP')}"
             for port in spec.get("ports") or []]
    ingress = (item.get("status", {}).get("loadBalancer") or {}).get("ingress") or []
    external = [entry.get("hostname") or entry.get("ip") for entry in ingress if entry.get("hostname") or entry.get("ip")]
    return {"name": name, "namespace": namespace, "createdAt": created, "type": spec.get("type", "ClusterIP"),
            "clusterIP": spec.get("clusterIP", ""), "ports": ports, "external": external,
            "selector": spec.get("selector") or {}}


def _ingress(item):
    name, namespace, created = _meta(item)
    spec = item.get("spec", {})
    hosts, backends = [], set()
    default = (spec.get("defaultBackend") or {}).get("service", {}).get("name")
    if default:
        backends.add(default)
    for rule in spec.get("rules") or []:
        if rule.get("host"):
            hosts.append(rule["host"])
        for path in (rule.get("http") or {}).get("paths") or []:
            service = (path.get("backend") or {}).get("service", {}).get("name")
            if service:
                backends.add(service)
    lb = (item.get("status", {}).get("loadBalancer") or {}).get("ingress") or []
    return {"name": name, "namespace": namespace, "createdAt": created, "hosts": hosts,
            "backends": sorted(backends), "address": ", ".join(entry.get("hostname") or entry.get("ip") or "" for entry in lb).strip(", "),
            "className": spec.get("ingressClassName", "")}


def _quantity_millis(value):
    value = str(value or "0")
    if value.endswith("n"):
        return int(value[:-1]) / 1_000_000
    if value.endswith("u"):
        return int(value[:-1]) / 1_000
    if value.endswith("m"):
        return float(value[:-1])
    return float(value) * 1000


_MEMORY_UNITS = {"Ki": 1024, "Mi": 1024 ** 2, "Gi": 1024 ** 3, "Ti": 1024 ** 4, "K": 1000, "M": 1000 ** 2, "G": 1000 ** 3}


def _quantity_bytes(value):
    value = str(value or "0")
    for suffix, factor in _MEMORY_UNITS.items():
        if value.endswith(suffix):
            return int(float(value[: -len(suffix)]) * factor)
    return int(float(value))


def _pod_usage(context, namespace):
    """CPU/memory per pod from metrics-server, or {} when it isn't installed."""
    path = f"/apis/metrics.k8s.io/v1beta1/namespaces/{namespace}/pods" if namespace else "/apis/metrics.k8s.io/v1beta1/pods"
    try:
        code, out, _ = kubectl(context, "get", "--raw", path, timeout=15)
        if code:
            return None
        usage = {}
        for item in json.loads(out).get("items", []):
            cpu = sum(_quantity_millis(c.get("usage", {}).get("cpu")) for c in item.get("containers", []))
            memory = sum(_quantity_bytes(c.get("usage", {}).get("memory")) for c in item.get("containers", []))
            meta = item.get("metadata", {})
            usage[(meta.get("namespace", ""), meta.get("name", ""))] = (round(cpu), memory)
        return usage
    except (ClusterError, json.JSONDecodeError, ValueError):
        return None


def _selects(selector, labels):
    return bool(selector) and all(labels.get(key) == value for key, value in selector.items())


def build_flow(ingresses, services, workloads, pods):
    """Ingress → Service → workload graph from selectors and backends."""
    nodes, edges = {}, set()

    def add(kind, namespace, name, healthy=True, detail=""):
        node_id = f"{kind}/{namespace}/{name}"
        nodes.setdefault(node_id, {"id": node_id, "kind": kind, "name": name, "namespace": namespace, "healthy": healthy, "detail": detail})
        return node_id

    workload_health = {(w["kind"], w["namespace"], w["name"]): w for w in workloads}
    service_ids = {}
    for service in services:
        targets = set()
        for pod in pods:
            if pod["namespace"] == service["namespace"] and _selects(service["selector"], pod["labels"]):
                if pod["owner"] and pod["ownerKind"] in ("Deployment", "StatefulSet", "DaemonSet"):
                    targets.add((pod["ownerKind"], pod["owner"]))
                else:
                    targets.add(("Pod", pod["name"]))
        service_id = add("Service", service["namespace"], service["name"], detail=service["type"])
        service_ids[(service["namespace"], service["name"])] = service_id
        for kind, name in sorted(targets):
            workload = workload_health.get((kind, service["namespace"], name))
            detail = f"{workload['ready']}/{workload['desired']} ready" if workload else ""
            target = add(kind, service["namespace"], name, healthy=workload["healthy"] if workload else True, detail=detail)
            edges.add((service_id, target))
    for ingress in ingresses:
        ingress_id = add("Ingress", ingress["namespace"], ingress["name"], detail=", ".join(ingress["hosts"][:2]))
        for backend in ingress["backends"]:
            service_id = service_ids.get((ingress["namespace"], backend))
            if service_id:
                edges.add((ingress_id, service_id))
    # Big clusters: keep what is connected to an ingress first, then other services.
    truncated = False
    if len(nodes) > MAX_FLOW_NODES:
        keep = set()
        frontier = [node_id for node_id in nodes if node_id.startswith("Ingress/")]
        while frontier and len(keep) < MAX_FLOW_NODES:
            node_id = frontier.pop(0)
            if node_id in keep:
                continue
            keep.add(node_id)
            frontier += [target for source, target in sorted(edges) if source == node_id]
        for node_id in sorted(nodes):
            if len(keep) >= MAX_FLOW_NODES:
                break
            if node_id.startswith("Service/") and node_id not in keep:
                keep.add(node_id)
                keep.update(target for source, target in edges if source == node_id)
        nodes = {node_id: node for node_id, node in nodes.items() if node_id in keep}
        edges = {(a, b) for a, b in edges if a in keep and b in keep}
        truncated = True
    return {"nodes": sorted(nodes.values(), key=lambda node: node["id"]), "edges": [{"from": a, "to": b} for a, b in sorted(edges)], "truncated": truncated}


def overview(context, namespace=""):
    _connection(context)
    namespace = _namespace(namespace)

    def compute():
        usage_box = {}
        metrics_thread = threading.Thread(target=lambda: usage_box.setdefault("usage", _pod_usage(context, namespace)), daemon=True)
        metrics_thread.start()
        items, warnings = _get_list(context, OVERVIEW_KINDS, namespace)
        metrics_thread.join(timeout=20)
        usage = usage_box.get("usage")
        by_kind = {}
        for item in items:
            by_kind.setdefault(item.get("kind", ""), []).append(item)
        replicaset_owner = {}
        for rs in by_kind.get("ReplicaSet", []):
            name, ns, _ = _meta(rs)
            kind, owner = _owner(rs)
            if kind:
                replicaset_owner[(ns, name)] = (kind, owner)
        pods = [_pod(item, replicaset_owner, usage or {}) for item in by_kind.get("Pod", [])]
        pods.sort(key=lambda pod: (pod["healthy"], pod["namespace"], pod["name"]))
        workloads = [_workload(item) for kind in ("Deployment", "StatefulSet", "DaemonSet") for item in by_kind.get(kind, [])]
        workloads.sort(key=lambda w: (w["healthy"], w["namespace"], w["name"]))
        services = [_service(item) for item in by_kind.get("Service", [])]
        services.sort(key=lambda s: (s["namespace"], s["name"]))
        ingresses = [_ingress(item) for item in by_kind.get("Ingress", [])]
        nodes = by_kind.get("Node", [])
        ready_nodes = sum(1 for node in nodes if any(c.get("type") == "Ready" and c.get("status") == "True"
                                                     for c in node.get("status", {}).get("conditions", [])))
        flow = build_flow(ingresses, services, workloads, pods)
        for pod in pods:
            pod.pop("labels", None)
        for service in services:
            service.pop("selector", None)
        return {
            "context": context, "namespace": namespace, "fetchedAt": datetime.now(timezone.utc).isoformat(),
            "namespaces": sorted(_meta(item)[0] for item in by_kind.get("Namespace", [])),
            "nodes": {"total": len(nodes), "ready": ready_nodes},
            "summary": {"pods": len(pods), "podsHealthy": sum(1 for pod in pods if pod["healthy"]),
                        "workloads": len(workloads), "workloadsHealthy": sum(1 for w in workloads if w["healthy"]),
                        "services": len(services), "ingresses": len(ingresses)},
            "pods": pods[:MAX_PODS], "podsTruncated": len(pods) > MAX_PODS,
            "workloads": workloads, "services": services, "ingresses": ingresses,
            "metrics": usage is not None, "flow": flow, "warnings": warnings,
        }

    return _cached(("overview", context, namespace), compute)


def _event_time(item):
    return (item.get("lastTimestamp") or item.get("eventTime") or (item.get("series") or {}).get("lastObservedTime")
            or item.get("firstTimestamp") or item.get("metadata", {}).get("creationTimestamp") or "")


def events(context, namespace=""):
    _connection(context)
    namespace = _namespace(namespace)

    def compute():
        items, warnings = _get_list(context, "events", namespace)
        rows = []
        for item in items:
            involved = item.get("involvedObject") or item.get("regarding") or {}
            rows.append({
                "type": item.get("type", "Normal"), "reason": item.get("reason", ""),
                "message": (item.get("message") or item.get("note") or "").strip(),
                "kind": involved.get("kind", ""), "name": involved.get("name", ""),
                "namespace": item.get("metadata", {}).get("namespace", ""),
                "count": item.get("count") or (item.get("series") or {}).get("count") or 1,
                "time": _event_time(item),
            })
        rows.sort(key=lambda row: row["time"], reverse=True)
        return {"context": context, "namespace": namespace, "fetchedAt": datetime.now(timezone.utc).isoformat(),
                "events": rows[:MAX_EVENTS], "total": len(rows),
                "warnings": sum(1 for row in rows if row["type"] == "Warning"), "errors": warnings}

    return _cached(("events", context, namespace), compute)
