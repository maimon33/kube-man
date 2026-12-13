"""Read-only Kubernetes views for the console tiles, per cluster connection.

Used by the kubeman-aws service (docker/aws-discovery-api.py). Every call runs
kubectl against the managed kubeconfig (one context per connection, see
kubeman_connections.py), so it authenticates with the connection's IAM identity
and goes through its SSM/SSH tunnel exactly like the terminal does.

  overview(context, namespace)  pods, workloads, services, ingresses, nodes,
                                namespaces, CPU/memory (if metrics-server), insights
  events(context, namespace)    newest events first
  flow(context, namespace, …)   traffic in and dependencies out (kubeman_flow.py)
  detail(context, ns, kind, n)  one object: containers, conditions, pods,
                                revisions, events, insights, allowed actions
  logs / manifest               container logs, YAML (never Secrets)
  act(…)                        restart, scale, roll back, delete pod, run
                                CronJob now; every attempt is logged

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
import kubeman_flow

NAMESPACE_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")
RESOURCES = {
    "Pod": "pods", "Deployment": "deployments", "StatefulSet": "statefulsets", "DaemonSet": "daemonsets",
    "ReplicaSet": "replicasets", "Job": "jobs", "CronJob": "cronjobs", "Service": "services",
    "Ingress": "ingresses", "PersistentVolumeClaim": "persistentvolumeclaims",
}
FLOW_KINDS = ("pods,replicasets,deployments,statefulsets,daemonsets,jobs,cronjobs,services,ingresses,"
              "persistentvolumeclaims,configmaps,serviceaccounts,horizontalpodautoscalers")
DETAIL_KINDS = "pods,replicasets,jobs,events,horizontalpodautoscalers,serviceaccounts"
MAX_LOG_CHARS = 1_000_000
ACTIONS_FILE = connections.STATE_DIR / "actions.jsonl"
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


def _name(value):
    value = (value or "").strip()
    if not value or len(value) > 253 or not NAME_RE.match(value):
        raise ClusterError("Invalid name")
    return value


def _kind(value):
    if value not in RESOURCES:
        raise ClusterError(f"Unsupported kind: {value}")
    return value


def clear_cache(context):
    with _cache_lock:
        for key in [key for key in _cache if len(key) > 1 and key[1] == context]:
            _cache.pop(key, None)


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
    last = next((c.get("lastState", {}).get("terminated", {}).get("reason") for c in containers
                 if c.get("lastState", {}).get("terminated", {}).get("reason")), "")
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
        "lastReason": last,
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


def _overview_insights(pods, workloads, node_items):
    """The few things most worth a look, worst first."""
    found = []
    for node in node_items:
        if not any(c.get("type") == "Ready" and c.get("status") == "True" for c in node.get("status", {}).get("conditions", [])):
            found.append(("error", "Node", "", _meta(node)[0], "Node is not ready"))
        for condition in node.get("status", {}).get("conditions", []):
            if condition.get("type") in ("MemoryPressure", "DiskPressure", "PIDPressure") and condition.get("status") == "True":
                found.append(("warning", "Node", "", _meta(node)[0], f"{condition['type']} on the node"))
    for workload in workloads:
        if not workload["healthy"]:
            found.append(("error" if workload["ready"] == 0 else "warning", workload["kind"], workload["namespace"], workload["name"],
                          f"{workload['ready']}/{workload['desired']} ready"))
    for pod in pods:
        status, last, restarts = pod["status"], pod["lastReason"], pod["restarts"]
        if status in ("CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError", "OOMKilled", "Error"):
            title = status
            if last and last != status:
                title += f" · last exit {last}"
            if restarts:
                title += f" · {restarts} restarts"
            found.append(("error", "Pod", pod["namespace"], pod["name"], title))
        elif pod["phase"] == "Pending":
            found.append(("warning", "Pod", pod["namespace"], pod["name"], "Pending: not scheduled or still starting"))
        elif last == "OOMKilled":
            found.append(("warning", "Pod", pod["namespace"], pod["name"], f"Was OOM-killed ({restarts} restarts)"))
        elif restarts >= 5:
            found.append(("warning", "Pod", pod["namespace"], pod["name"], f"{restarts} restarts" + (f" (last: {last})" if last else "")))
    found.sort(key=lambda row: (row[0] != "error", row[2], row[3]))
    return [{"level": level, "kind": kind, "namespace": ns, "name": name, "title": title} for level, kind, ns, name, title in found[:25]], len(found)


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
        insights, insight_total = _overview_insights(pods, workloads, nodes)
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
            "metrics": usage is not None, "insights": insights, "insightTotal": insight_total, "warnings": warnings,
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


# ------------------------------------------------------------------- flow ---

def flow(context, namespace="", direction="all", hide_system=True):
    _connection(context)
    namespace = _namespace(namespace)
    direction = direction if direction in kubeman_flow.COLUMNS else "all"

    def compute():
        items, warnings = _get_list(context, FLOW_KINDS, namespace)
        graph = kubeman_flow.build(items, direction, hide_system, namespace)
        graph.update({"context": context, "namespace": namespace, "warnings": warnings,
                      "fetchedAt": datetime.now(timezone.utc).isoformat()})
        return graph

    return _cached(("flow", context, namespace, direction, bool(hide_system)), compute)


# ----------------------------------------------------------------- detail ---

def _get_one(context, namespace, kind, name, output="json"):
    code, out, err = kubectl(context, "get", RESOURCES[kind], name, "-n", namespace, "-o", output)
    if code:
        line = _error_line(err)
        if "NotFound" in line or "not found" in line:
            raise ClusterError(f"{kind} {namespace}/{name} no longer exists", code="not_found")
        raise _explain(context, line)
    return json.loads(out) if output == "json" else out


def _resources(container):
    resources = container.get("resources") or {}
    return {"requests": resources.get("requests") or {}, "limits": resources.get("limits") or {}}


def _image_tag(image):
    last = image.rsplit("/", 1)[-1]
    if "@" in last:
        return "digest"
    return last.split(":", 1)[1] if ":" in last else ""


def _spec_insights(pod_spec, long_running):
    """Findings about how containers are configured (template or pod spec)."""
    found = []
    for container in pod_spec.get("containers") or []:
        name = container.get("name", "")
        res = _resources(container)
        tag = _image_tag(container.get("image", ""))
        if tag in ("", "latest"):
            found.append(("warning", f"{name}: image has no fixed tag", f"{container.get('image')} — “latest” changes under you; pin a version or digest."))
        if not res["requests"].get("cpu") and not res["requests"].get("memory"):
            found.append(("warning", f"{name}: no CPU/memory requests", "The scheduler can’t place it well and it is first to be evicted under pressure."))
        if not res["limits"].get("memory"):
            found.append(("info", f"{name}: no memory limit", "A leak can take memory from everything else on the node."))
        if long_running and container.get("ports") and not container.get("readinessProbe"):
            found.append(("info", f"{name}: no readiness probe", "Traffic is sent as soon as the process starts, even before it can serve."))
    return found


def _container_rows(pod):
    spec_by_name = {c.get("name"): c for c in (pod.get("spec") or {}).get("containers") or []}
    rows, found = [], []
    for status in (pod.get("status") or {}).get("containerStatuses") or []:
        name = status.get("name", "")
        spec = spec_by_name.get(name, {})
        state_name, state = next(iter((status.get("state") or {}).items()), ("unknown", {}))
        last = (status.get("lastState") or {}).get("terminated") or {}
        row = {
            "name": name, "image": status.get("image") or spec.get("image", ""), "ready": bool(status.get("ready")),
            "restarts": status.get("restartCount", 0), "state": state_name, "reason": (state or {}).get("reason", ""),
            "message": ((state or {}).get("message") or "")[:400], "startedAt": (state or {}).get("startedAt", ""),
            "lastTermination": {"reason": last.get("reason", ""), "exitCode": last.get("exitCode"), "finishedAt": last.get("finishedAt", "")} if last else None,
            **_resources(spec),
            "ports": [f"{p.get('containerPort')}/{p.get('protocol', 'TCP')}" for p in spec.get("ports") or []],
            "probes": [probe for probe in ("liveness", "readiness", "startup") if spec.get(f"{probe}Probe")],
        }
        rows.append(row)
        limit = row["limits"].get("memory", "")
        if row["reason"] == "CrashLoopBackOff":
            exit_text = f" Last exit: {last.get('reason', '')} (code {last.get('exitCode')})." if last else ""
            found.append(("error", f"{name} is crash-looping", f"Restarted {row['restarts']} times.{exit_text} Check its previous logs."))
        elif row["reason"] in ("ImagePullBackOff", "ErrImagePull", "InvalidImageName"):
            found.append(("error", f"{name} can’t pull its image", f"{row['image']}: {row['message'] or row['reason']}"))
        elif row["reason"] in ("CreateContainerConfigError", "CreateContainerError"):
            found.append(("error", f"{name} can’t start", row["message"] or row["reason"]))
        if last.get("reason") == "OOMKilled" or row["reason"] == "OOMKilled":
            found.append(("error" if row["reason"] in ("CrashLoopBackOff", "OOMKilled") else "warning",
                          f"{name} was killed for using too much memory",
                          f"Memory limit {limit or 'not set (node ran out)'}; raise it or fix the leak." ))
        elif row["restarts"] and row["reason"] != "CrashLoopBackOff":
            when = f" at {last.get('finishedAt')}" if last.get("finishedAt") else ""
            found.append(("warning", f"{name} restarted {row['restarts']}×", f"Last exit: {last.get('reason', 'unknown')} (code {last.get('exitCode')}){when}." if last else "Check its previous logs."))
    return rows, found


def _event_rows(event_items, names):
    rows = []
    for item in event_items:
        involved = item.get("involvedObject") or item.get("regarding") or {}
        if involved.get("name") not in names:
            continue
        rows.append({"type": item.get("type", "Normal"), "reason": item.get("reason", ""),
                     "message": (item.get("message") or item.get("note") or "").strip(), "kind": involved.get("kind", ""),
                     "name": involved.get("name", ""), "count": item.get("count") or 1, "time": _event_time(item)})
    rows.sort(key=lambda row: row["time"], reverse=True)
    return rows[:60]


def _event_insights(events_rows):
    found, seen = [], set()
    for row in events_rows:
        if row["type"] != "Warning" or row["reason"] in seen:
            continue
        seen.add(row["reason"])
        title = {"FailedScheduling": "Can’t be scheduled", "Unhealthy": "Health probe failing", "FailedMount": "Volume won’t mount",
                 "FailedAttachVolume": "Volume won’t attach", "BackOff": "Container keeps failing",
                 "FailedCreatePodSandBox": "Pod network/sandbox failed", "Evicted": "Pod was evicted",
                 "ProvisioningFailed": "Volume provisioning failed"}.get(row["reason"], row["reason"])
        found.append(("warning", f"{title} ({row['kind'].lower()}/{row['name']})", row["message"][:300]))
    return found


def _actions_for(kind):
    return {"Pod": ["logs", "exec", "delete"], "Deployment": ["logs", "restart", "scale", "rollback"],
            "StatefulSet": ["logs", "restart", "scale"], "DaemonSet": ["logs", "restart"], "ReplicaSet": ["logs"],
            "Job": ["logs"], "CronJob": ["run"], "Service": [], "Ingress": [], "PersistentVolumeClaim": []}[kind]


def detail(context, namespace, kind, name):
    _connection(context)
    namespace, kind, name = _namespace(namespace), _kind(kind), _name(name)
    if not namespace:
        raise ClusterError("Pick the object's namespace")
    obj = _get_one(context, namespace, kind, name)
    related, warnings = _get_list(context, DETAIL_KINDS, namespace)
    if kind in ("Service", "Ingress", "PersistentVolumeClaim"):
        extra, more = _get_list(context, "services,persistentvolumeclaims", namespace)
        related += extra
        warnings += more
    by_kind = {}
    for item in related:
        by_kind.setdefault(item.get("kind", ""), []).append(item)
    meta, spec, status = obj.get("metadata", {}), obj.get("spec") or {}, obj.get("status") or {}
    found, facts = [], []
    result = {"kind": kind, "name": name, "namespace": namespace, "createdAt": meta.get("creationTimestamp", ""),
              "labels": meta.get("labels") or {}, "facts": facts, "containers": [], "pods": [], "revisions": [],
              "conditions": [{"type": c.get("type"), "status": c.get("status"), "reason": c.get("reason", ""),
                              "message": (c.get("message") or "")[:300]} for c in status.get("conditions") or []],
              "actions": _actions_for(kind), "warnings": warnings}

    rs_owner = {_meta(rs)[0]: _owner(rs) for rs in by_kind.get("ReplicaSet", [])}
    job_owner = {_meta(job)[0]: _owner(job) for job in by_kind.get("Job", [])}

    def controller_of(pod):
        owner_kind, owner = _owner(pod)
        if owner_kind == "ReplicaSet" and rs_owner.get(owner, ("", ""))[0]:
            return rs_owner[owner]
        if owner_kind == "Job" and job_owner.get(owner, ("", ""))[0] == "CronJob":
            return job_owner[owner]
        return owner_kind, owner

    pods = by_kind.get("Pod", [])
    if kind == "Pod":
        member_pods = [obj]
    elif kind == "Service":
        selector = spec.get("selector") or {}
        member_pods = [pod for pod in pods if selector and all((pod["metadata"].get("labels") or {}).get(k) == v for k, v in selector.items())]
    elif kind == "PersistentVolumeClaim":
        member_pods = [pod for pod in pods if any((v.get("persistentVolumeClaim") or {}).get("claimName") == name
                                                  for v in pod.get("spec", {}).get("volumes") or [])]
    elif kind == "Ingress":
        member_pods = []
    else:
        member_pods = [pod for pod in pods if controller_of(pod) == (kind, name) or _owner(pod) == (kind, name)]
    usage = {}
    rs_map = {(namespace, rs_name): owner for rs_name, owner in rs_owner.items() if owner[0]}
    result["pods"] = [_pod(pod, rs_map, usage) for pod in member_pods]
    for row, pod in zip(result["pods"], member_pods):
        row.pop("labels", None)
        row["containers"] = [c.get("name") for c in pod.get("spec", {}).get("containers") or []]
    names = {name} | {_meta(pod)[0] for pod in member_pods}
    names |= {_meta(rs)[0] for rs in by_kind.get("ReplicaSet", []) if _owner(rs) == (kind, name)}
    names |= {_meta(job)[0] for job in by_kind.get("Job", []) if _owner(job) == (kind, name)}
    result["events"] = _event_rows(by_kind.get("Event", []), names)

    template_spec = (spec.get("template") or {}).get("spec") or {}
    if kind == "CronJob":
        template_spec = (((spec.get("jobTemplate") or {}).get("spec") or {}).get("template") or {}).get("spec") or {}

    if kind == "Pod":
        rows, container_found = _container_rows(obj)
        result["containers"] = rows
        found += container_found
        scheduled = next((c for c in status.get("conditions") or [] if c.get("type") == "PodScheduled"), {})
        if scheduled.get("status") == "False":
            found.append(("error", "Not scheduled", scheduled.get("message") or scheduled.get("reason", "")))
        if status.get("reason") == "Evicted":
            found.append(("error", "Evicted", status.get("message", "")))
        owner = controller_of(obj)
        facts += [("Status", result["pods"][0]["status"]), ("Node", spec.get("nodeName", "—")), ("Pod IP", status.get("podIP", "—")),
                  ("QoS", status.get("qosClass", "—")), ("Owner", f"{owner[0]}/{owner[1]}" if owner[0] else "none (bare pod)"),
                  ("Service account", spec.get("serviceAccountName", "default"))]
        found += _spec_insights(spec, long_running=owner[0] in ("Deployment", "StatefulSet", "DaemonSet"))
        result["owner"] = {"kind": owner[0], "name": owner[1]} if owner[0] in RESOURCES else None
    elif kind in ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet"):
        if kind == "DaemonSet":
            desired, ready, updated, available = (status.get(k, 0) for k in ("desiredNumberScheduled", "numberReady", "updatedNumberScheduled", "numberAvailable"))
        else:
            desired, ready, updated, available = spec.get("replicas", 1), status.get("readyReplicas", 0), status.get("updatedReplicas", 0), status.get("availableReplicas", 0)
        result["replicas"] = {"desired": desired, "ready": ready, "updated": updated, "available": available}
        strategy = (spec.get("strategy") or spec.get("updateStrategy") or {}).get("type", "")
        facts += [("Replicas", f"{ready}/{desired} ready · {updated} updated · {available} available"), ("Strategy", strategy or "—"),
                  ("Selector", ", ".join(f"{k}={v}" for k, v in ((spec.get("selector") or {}).get("matchLabels") or {}).items()) or "—"),
                  ("Images", ", ".join(c.get("image", "") for c in template_spec.get("containers") or []))]
        if ready < desired:
            found.append(("error" if ready == 0 else "warning", f"{ready} of {desired} replicas ready", "See the pods below for why."))
        if kind != "DaemonSet" and updated < desired:
            found.append(("info", "Rollout in progress", f"{updated} of {desired} replicas run the newest template."))
        for condition in status.get("conditions") or []:
            if condition.get("reason") == "ProgressDeadlineExceeded":
                found.append(("error", "Rollout is stuck", condition.get("message", "")))
            if condition.get("type") == "ReplicaFailure" and condition.get("status") == "True":
                found.append(("error", "Can’t create pods", condition.get("message", "")))
        if kind in ("Deployment", "StatefulSet") and desired == 1:
            found.append(("info", "Single replica", "Every restart or node change means downtime."))
        found += _spec_insights(template_spec, long_running=True)
        pod_found = []
        for pod in member_pods:
            for level, title, text in _container_rows(pod)[1]:
                pod_found.append((level, f"{_meta(pod)[0]}: {title}", text))
        found += pod_found[:6]
        if kind == "Deployment":
            current = (meta.get("annotations") or {}).get("deployment.kubernetes.io/revision", "")
            for rs in by_kind.get("ReplicaSet", []):
                if _owner(rs) != ("Deployment", name):
                    continue
                revision = ((rs.get("metadata") or {}).get("annotations") or {}).get("deployment.kubernetes.io/revision", "")
                rs_spec = ((rs.get("spec") or {}).get("template") or {}).get("spec") or {}
                result["revisions"].append({"revision": int(revision) if revision.isdigit() else 0, "replicaSet": _meta(rs)[0],
                                            "images": [c.get("image", "") for c in rs_spec.get("containers") or []],
                                            "replicas": (rs.get("status") or {}).get("replicas", 0),
                                            "createdAt": rs.get("metadata", {}).get("creationTimestamp", ""), "current": revision == current})
            result["revisions"].sort(key=lambda row: row["revision"], reverse=True)
        for hpa in by_kind.get("HorizontalPodAutoscaler", []):
            target = (hpa.get("spec") or {}).get("scaleTargetRef") or {}
            if (target.get("kind"), target.get("name")) == (kind, name):
                hspec, hstatus = hpa.get("spec") or {}, hpa.get("status") or {}
                result["hpa"] = {"min": hspec.get("minReplicas", 1), "max": hspec.get("maxReplicas"),
                                 "current": hstatus.get("currentReplicas"), "desired": hstatus.get("desiredReplicas")}
                facts.append(("Autoscaler", f"{result['hpa']['min']}–{result['hpa']['max']} replicas (now {result['hpa']['current']})"))
                if hstatus.get("currentReplicas") and hstatus.get("currentReplicas") >= hspec.get("maxReplicas", 10 ** 9):
                    found.append(("warning", "Autoscaler is at its maximum", "Load may need more than it is allowed to add."))
                if "scale" in result["actions"]:
                    result["scaleNote"] = "An autoscaler manages this workload; it will override manual scaling."
    elif kind in ("Job", "CronJob"):
        if kind == "Job":
            facts += [("Completions", f"{status.get('succeeded', 0)} succeeded · {status.get('failed', 0)} failed · {status.get('active', 0)} active")]
            if status.get("failed") and not status.get("succeeded"):
                found.append(("error", "Job failed", f"{status.get('failed')} failed attempts. Check the logs of its pods."))
        else:
            facts += [("Schedule", spec.get("schedule", "")), ("Suspended", "yes" if spec.get("suspend") else "no"),
                      ("Last run", status.get("lastScheduleTime", "never")), ("Last success", status.get("lastSuccessfulTime", "—"))]
            if spec.get("suspend"):
                found.append(("info", "Suspended", "No new runs are scheduled."))
        found += _spec_insights(template_spec, long_running=False)
    elif kind == "Service":
        ready = [pod for pod in result["pods"] if pod["healthy"]]
        lb = (status.get("loadBalancer") or {}).get("ingress") or []
        facts += [("Type", spec.get("type", "ClusterIP")), ("Cluster IP", spec.get("clusterIP", "—")),
                  ("Ports", ", ".join(f"{p.get('port')}→{p.get('targetPort', p.get('port'))}/{p.get('protocol', 'TCP')}" for p in spec.get("ports") or []) or "—"),
                  ("Selector", ", ".join(f"{k}={v}" for k, v in (spec.get("selector") or {}).items()) or "none"),
                  ("Endpoints", f"{len(ready)} ready of {len(result['pods'])} pods")]
        if lb:
            facts.append(("Address", ", ".join(entry.get("hostname") or entry.get("ip") or "" for entry in lb)))
        if spec.get("type") == "ExternalName":
            facts.append(("External name", spec.get("externalName", "")))
        elif not spec.get("selector"):
            found.append(("info", "No selector", "Endpoints are managed by hand or by a controller."))
        elif not result["pods"]:
            found.append(("error", "No endpoints", "The selector matches no pods, so traffic to this service fails."))
        elif not ready:
            found.append(("error", "No ready endpoints", "Pods match, but none are ready."))
        if spec.get("type") == "LoadBalancer" and not lb:
            found.append(("warning", "Load balancer has no address", "Check the AWS Load Balancer Controller and the events below."))
    elif kind == "Ingress":
        services = {_meta(item)[0] for item in by_kind.get("Service", [])}
        routes = []
        for rule in spec.get("rules") or []:
            for path in (rule.get("http") or {}).get("paths") or []:
                backend = (path.get("backend") or {}).get("service") or {}
                port = (backend.get("port") or {}).get("number") or (backend.get("port") or {}).get("name", "")
                routes.append(f"{rule.get('host', '*')}{path.get('path', '/')} → {backend.get('name')}:{port}")
                if backend.get("name") and backend["name"] not in services:
                    found.append(("error", f"Backend “{backend['name']}” missing", f"{rule.get('host', '*')}{path.get('path', '/')} routes to a service that doesn’t exist."))
        lb = (status.get("loadBalancer") or {}).get("ingress") or []
        facts += [("Class", spec.get("ingressClassName", "—")), ("Address", ", ".join(e.get("hostname") or e.get("ip") or "" for e in lb) or "not assigned"),
                  ("Routes", " · ".join(routes) or "default backend only"), ("TLS", ", ".join(h for t in spec.get("tls") or [] for h in t.get("hosts") or []) or "none")]
        if not lb:
            found.append(("warning", "No address yet", "The ingress controller hasn’t provisioned a load balancer; see events."))
    elif kind == "PersistentVolumeClaim":
        annotations = meta.get("annotations") or {}
        facts += [("Status", status.get("phase", "")), ("Capacity", (status.get("capacity") or {}).get("storage") or ((spec.get("resources") or {}).get("requests") or {}).get("storage", "")),
                  ("Storage class", spec.get("storageClassName", "—")), ("Access", ", ".join(spec.get("accessModes") or [])),
                  ("Volume", spec.get("volumeName", "—")), ("Provisioner", annotations.get("volume.kubernetes.io/storage-provisioner", "—")),
                  ("Used by", ", ".join(_meta(pod)[0] for pod in member_pods) or "no pod")]
        if status.get("phase") != "Bound":
            found.append(("error", f"Claim is {status.get('phase', 'not bound')}", "See the events below (often: no matching storage class or zone)."))
        if not member_pods:
            found.append(("info", "Not mounted", "No pod uses this claim right now; it still costs storage."))

    if kind in ("Pod", "Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"):
        sa_name = (spec if kind == "Pod" else template_spec).get("serviceAccountName") or "default"
        sa = next((item for item in by_kind.get("ServiceAccount", []) if _meta(item)[0] == sa_name), None)
        role = ((sa or {}).get("metadata", {}).get("annotations") or {}).get("eks.amazonaws.com/role-arn", "")
        if role:
            facts.append(("AWS IAM role (IRSA)", role))
        claims = [v["persistentVolumeClaim"]["claimName"] for v in (spec if kind == "Pod" else template_spec).get("volumes") or [] if v.get("persistentVolumeClaim")]
        if claims:
            facts.append(("Volumes", ", ".join(claims)))

    found += _event_insights(result["events"])
    order = {"error": 0, "warning": 1, "info": 2}
    unique, seen = [], set()
    for level, title, text in sorted(found, key=lambda row: order[row[0]]):
        if title not in seen:
            seen.add(title)
            unique.append({"level": level, "title": title, "detail": text})
    result["insights"] = unique
    result["facts"] = [{"label": label, "value": str(value)} for label, value in facts]
    result["history"] = history(context, namespace, kind, name)
    return result


def logs(context, namespace, pod, container="", previous=False, tail=300):
    _connection(context)
    namespace, pod = _namespace(namespace), _name(pod)
    if not namespace:
        raise ClusterError("Pick the pod's namespace")
    try:
        tail = max(10, min(5000, int(tail)))
    except (TypeError, ValueError):
        tail = 300
    args = ["logs", pod, "-n", namespace, f"--tail={tail}", "--timestamps"]
    if container:
        args += ["-c", _name(container)]
    if previous:
        args.append("--previous")
    code, out, err = kubectl(context, *args, timeout=40)
    if code:
        line = _error_line(err)
        if "previous terminated container" in line or "not found" in line and previous:
            raise ClusterError("This container hasn’t restarted, so there is no previous run to show.", code="no_previous")
        if "waiting to start" in line or "ContainerCreating" in line:
            raise ClusterError(f"No logs yet: {line}", code="not_started")
        raise _explain(context, line)
    truncated = len(out) > MAX_LOG_CHARS
    return {"pod": pod, "namespace": namespace, "container": container, "previous": bool(previous), "tail": tail,
            "text": out[-MAX_LOG_CHARS:], "truncated": truncated, "fetchedAt": datetime.now(timezone.utc).isoformat()}


def manifest(context, namespace, kind, name):
    _connection(context)
    namespace, kind, name = _namespace(namespace), _kind(kind), _name(name)
    if not namespace:
        raise ClusterError("Pick the object's namespace")
    return {"kind": kind, "name": name, "namespace": namespace, "yaml": _get_one(context, namespace, kind, name, output="yaml")}


# ---------------------------------------------------------------- actions ---

ACTION_KINDS = {"restart": {"Deployment", "StatefulSet", "DaemonSet"}, "scale": {"Deployment", "StatefulSet"},
                "rollback": {"Deployment"}, "delete": {"Pod"}, "run": {"CronJob"}}
MAX_REPLICAS = 100


def _log_action(entry):
    try:
        ACTIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(ACTIONS_FILE, "a") as handle:
            handle.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def history(context, namespace="", kind="", name="", limit=30):
    try:
        lines = ACTIONS_FILE.read_text().splitlines()[-2000:]
    except OSError:
        return []
    rows = []
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("context") != context or (namespace and row.get("namespace") != namespace) \
                or (kind and row.get("kind") != kind) or (name and row.get("name") != name):
            continue
        rows.append(row)
        if len(rows) >= limit:
            break
    return rows


def act(context, namespace, kind, name, action, user="", replicas=None, revision=None):
    _connection(context)
    namespace, kind, name = _namespace(namespace), _kind(kind), _name(name)
    if not namespace:
        raise ClusterError("Pick the object's namespace")
    if kind not in ACTION_KINDS.get(action, set()):
        raise ClusterError(f"Can't {action} a {kind}")
    resource = f"{RESOURCES[kind]}/{name}"
    detail = ""
    if action == "restart":
        args = ["rollout", "restart", resource, "-n", namespace]
    elif action == "scale":
        try:
            replicas = int(replicas)
        except (TypeError, ValueError):
            raise ClusterError("Replicas must be a number") from None
        if not 0 <= replicas <= MAX_REPLICAS:
            raise ClusterError(f"Replicas must be between 0 and {MAX_REPLICAS}")
        args = ["scale", resource, f"--replicas={replicas}", "-n", namespace]
        detail = f"replicas={replicas}"
    elif action == "rollback":
        args = ["rollout", "undo", resource, "-n", namespace]
        if revision not in (None, "", 0):
            try:
                revision = int(revision)
            except (TypeError, ValueError):
                raise ClusterError("Revision must be a number") from None
            args.append(f"--to-revision={revision}")
            detail = f"revision={revision}"
    elif action == "delete":
        args = ["delete", "pod", name, "-n", namespace, "--wait=false"]
    else:  # run a CronJob now
        job = f"{name[:40].rstrip('-.')}-manual-{int(time.time()) % 1000000}"
        args = ["create", "job", job, f"--from=cronjob/{name}", "-n", namespace]
        detail = f"job={job}"
    code, out, err = kubectl(context, *args, timeout=40)
    entry = {"time": datetime.now(timezone.utc).isoformat(), "user": user or "unknown", "context": context, "namespace": namespace,
             "kind": kind, "name": name, "action": action, "detail": detail, "ok": code == 0,
             "result": (out.strip().splitlines() or [""])[-1][:300] if code == 0 else _error_line(err)[:300]}
    _log_action(entry)
    clear_cache(context)
    if code:
        line = _error_line(err)
        if "forbidden" in line.lower():
            raise ClusterError(f"The cluster refused: {line}. The connection's IAM identity needs write access "
                               "(for example AmazonEKSEditPolicy) — see Access in Cluster connections.", code="forbidden")
        raise _explain(context, line)
    return {"ok": True, "message": entry["result"], "action": action, "detail": detail}
