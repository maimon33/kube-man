"""Nodes for the console: what each node is (EKS node group / Karpenter /
Fargate, zone, instance, spot), what is reserved on it (pod requests vs
allocatable) and what it actually uses right now (metrics-server and the
kubelet's stats summary: CPU, memory, disk, image disk, network rates, PIDs).

No history is kept beyond the previous sample per node, which turns the
kubelet's byte counters into network rates between two refreshes.

  nodes(context)                  inventory, live usage, issues, cluster totals
  node_detail(context, name)      one node: pods with requests/usage, events,
                                  conditions, taints, labels, images
  node_action(context, name, …)   cordon, uncordon, drain (logged)
"""
import concurrent.futures
import json
import re
import threading
import time
from datetime import datetime, timezone

import kubeman_k8s as k8s

MAX_STATS_NODES = 40
_samples = {}
_samples_lock = threading.Lock()


def _parse_version(text):
    match = re.match(r"v?(\d+)\.(\d+)", text or "")
    return (int(match.group(1)), int(match.group(2))) if match else None


def _server_version(context):
    def compute():
        code, out, _ = k8s.kubectl(context, "get", "--raw", "/version", timeout=10)
        return json.loads(out).get("gitVersion", "") if code == 0 else ""
    try:
        return k8s._cached(("version", context), compute)
    except (k8s.ClusterError, json.JSONDecodeError):
        return ""


def _group(labels):
    """(kind, name) of what manages the node."""
    if labels.get("eks.amazonaws.com/compute-type") == "fargate":
        return "Fargate", labels.get("eks.amazonaws.com/fargate-profile", "")
    if labels.get("eks.amazonaws.com/compute-type") == "auto":
        return "EKS Auto Mode", labels.get("karpenter.sh/nodepool", "")
    if labels.get("eks.amazonaws.com/nodegroup"):
        return "Managed node group", labels["eks.amazonaws.com/nodegroup"]
    if labels.get("karpenter.sh/nodepool") or labels.get("karpenter.sh/provisioner-name"):
        return "Karpenter", labels.get("karpenter.sh/nodepool") or labels["karpenter.sh/provisioner-name"]
    if labels.get("alpha.eksctl.io/nodegroup-name"):
        return "eksctl node group", labels["alpha.eksctl.io/nodegroup-name"]
    return "Self-managed", ""


def _capacity_type(labels):
    value = (labels.get("eks.amazonaws.com/capacityType") or labels.get("karpenter.sh/capacity-type") or "").lower()
    return "spot" if value == "spot" else "on-demand" if value in ("on_demand", "on-demand") else ""


def _pod_requests(pod):
    """(cpu millis, memory bytes) requested and limited, like the scheduler counts them."""
    spec = pod.get("spec") or {}

    def total(containers, field, kind):
        reader = k8s._quantity_millis if kind == "cpu" else k8s._quantity_bytes
        return sum(reader(((c.get("resources") or {}).get(field) or {}).get(kind) or 0) for c in containers)

    containers = spec.get("containers") or []
    init = spec.get("initContainers") or []
    result = {}
    for field in ("requests", "limits"):
        for kind in ("cpu", "memory"):
            value = max(total(containers, field, kind), max((total([c], field, kind) for c in init), default=0))
            value += (k8s._quantity_millis if kind == "cpu" else k8s._quantity_bytes)((spec.get("overhead") or {}).get(kind) or 0)
            result[f"{field}.{kind}"] = value
    return result


def _node_metrics(context):
    try:
        code, out, _ = k8s.kubectl(context, "get", "--raw", "/apis/metrics.k8s.io/v1beta1/nodes", timeout=15)
        if code:
            return None
        return {item["metadata"]["name"]: (round(k8s._quantity_millis(item["usage"].get("cpu"))), k8s._quantity_bytes(item["usage"].get("memory")))
                for item in json.loads(out).get("items", [])}
    except (k8s.ClusterError, json.JSONDecodeError, KeyError, ValueError):
        return None


def _stats(context, name):
    try:
        code, out, _ = k8s.kubectl(context, "get", "--raw", f"/api/v1/nodes/{name}/proxy/stats/summary", timeout=15)
        return json.loads(out) if code == 0 else None
    except (k8s.ClusterError, json.JSONDecodeError):
        return None


def _all_stats(context, names):
    if not names:
        return {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(names))) as pool:
        return dict(zip(names, pool.map(lambda name: _stats(context, name), names)))


def _network_rates(context, name, summary):
    network = ((summary or {}).get("node") or {}).get("network") or {}
    interfaces = network.get("interfaces") or ([network] if "rxBytes" in network else [])
    if not interfaces:
        return None
    rx = sum(i.get("rxBytes") or 0 for i in interfaces)
    tx = sum(i.get("txBytes") or 0 for i in interfaces)
    now = time.monotonic()
    with _samples_lock:
        previous = _samples.get((context, name))
        _samples[(context, name)] = (now, rx, tx)
    if not previous or now - previous[0] < 0.05 or rx < previous[1] or tx < previous[2]:
        return {"rxBytes": rx, "txBytes": tx, "rxRate": None, "txRate": None}
    seconds = now - previous[0]
    return {"rxBytes": rx, "txBytes": tx, "rxRate": round((rx - previous[1]) / seconds), "txRate": round((tx - previous[2]) / seconds)}


def _pct(part, whole):
    return round(100 * part / whole, 1) if whole else None


def _node_row(context, node, pods, usage, summary, control_plane):
    meta, spec, status = node.get("metadata") or {}, node.get("spec") or {}, node.get("status") or {}
    name = meta.get("name", "")
    labels = meta.get("labels") or {}
    info = status.get("nodeInfo") or {}
    allocatable, capacity = status.get("allocatable") or {}, status.get("capacity") or {}
    conditions = {c.get("type"): c for c in status.get("conditions") or []}
    ready = (conditions.get("Ready") or {}).get("status") == "True"
    group_kind, group_name = _group(labels)
    provider = spec.get("providerID", "")
    addresses = {a.get("type"): a.get("address") for a in status.get("addresses") or []}

    running = [pod for pod in pods if ((pod.get("status") or {}).get("phase") not in ("Succeeded", "Failed"))]
    totals = {"requests.cpu": 0, "requests.memory": 0, "limits.cpu": 0, "limits.memory": 0}
    for pod in running:
        for key, value in _pod_requests(pod).items():
            totals[key] += value
    alloc_cpu = k8s._quantity_millis(allocatable.get("cpu"))
    alloc_mem = k8s._quantity_bytes(allocatable.get("memory"))
    alloc_pods = int(allocatable.get("pods") or 0)
    used_cpu, used_mem = usage.get(name, (None, None)) if usage else (None, None)

    node_stats = (summary or {}).get("node") or {}
    fs = node_stats.get("fs") or {}
    image_fs = ((summary or {}).get("node") or {}).get("runtime", {}).get("imageFs") or {}
    rlimit = node_stats.get("rlimit") or {}
    memory_stats = node_stats.get("memory") or {}
    if used_cpu is None and (node_stats.get("cpu") or {}).get("usageNanoCores") is not None:
        used_cpu = round(node_stats["cpu"]["usageNanoCores"] / 1_000_000)
    if used_mem is None and memory_stats.get("workingSetBytes") is not None:
        used_mem = memory_stats["workingSetBytes"]
    network = _network_rates(context, name, summary)

    row = {
        "name": name, "createdAt": meta.get("creationTimestamp", ""), "ready": ready,
        "unschedulable": bool(spec.get("unschedulable")),
        "roles": sorted(key.split("/", 1)[1] for key in labels if key.startswith("node-role.kubernetes.io/")),
        "group": {"kind": group_kind, "name": group_name}, "capacityType": _capacity_type(labels),
        "instanceType": labels.get("node.kubernetes.io/instance-type") or labels.get("beta.kubernetes.io/instance-type", ""),
        "zone": labels.get("topology.kubernetes.io/zone") or labels.get("failure-domain.beta.kubernetes.io/zone", ""),
        "region": labels.get("topology.kubernetes.io/region", ""),
        "instanceId": provider.rsplit("/", 1)[-1] if provider.startswith("aws://") else "",
        "internalIP": addresses.get("InternalIP", ""), "externalIP": addresses.get("ExternalIP", ""), "hostname": addresses.get("Hostname", ""),
        "kubelet": info.get("kubeletVersion", ""), "os": info.get("osImage", ""), "kernel": info.get("kernelVersion", ""),
        "runtime": info.get("containerRuntimeVersion", ""), "arch": info.get("architecture", ""),
        "taints": [f"{t.get('key')}{'=' + t['value'] if t.get('value') else ''}:{t.get('effect')}" for t in spec.get("taints") or []],
        "cpu": {"allocatable": round(alloc_cpu), "capacity": round(k8s._quantity_millis(capacity.get("cpu"))),
                "requested": round(totals["requests.cpu"]), "limits": round(totals["limits.cpu"]), "used": used_cpu},
        "memory": {"allocatable": alloc_mem, "capacity": k8s._quantity_bytes(capacity.get("memory")),
                   "requested": totals["requests.memory"], "limits": totals["limits.memory"], "used": used_mem,
                   "available": memory_stats.get("availableBytes")},
        "pods": {"allocatable": alloc_pods, "running": len(running)},
        "gpu": int(allocatable.get("nvidia.com/gpu") or 0),
        "ephemeral": {"allocatable": k8s._quantity_bytes(allocatable.get("ephemeral-storage") or 0)},
        "disk": {"capacity": fs.get("capacityBytes"), "used": fs.get("usedBytes"), "available": fs.get("availableBytes"),
                 "inodes": fs.get("inodes"), "inodesFree": fs.get("inodesFree")} if fs else None,
        "imageDisk": {"capacity": image_fs.get("capacityBytes"), "used": image_fs.get("usedBytes")} if image_fs else None,
        "network": network,
        "pids": {"max": rlimit.get("maxpid"), "running": rlimit.get("curproc")} if rlimit else None,
        "images": len(status.get("images") or []),
        "conditions": [{"type": c.get("type"), "status": c.get("status"), "reason": c.get("reason", ""), "message": (c.get("message") or "")[:200],
                        "since": c.get("lastTransitionTime", "")} for c in status.get("conditions") or []],
    }
    row["percent"] = {
        "cpuRequested": _pct(row["cpu"]["requested"], alloc_cpu), "memRequested": _pct(row["memory"]["requested"], alloc_mem),
        "cpuUsed": _pct(used_cpu, alloc_cpu) if used_cpu is not None else None, "memUsed": _pct(used_mem, alloc_mem) if used_mem is not None else None,
        "pods": _pct(len(running), alloc_pods), "disk": _pct(fs.get("usedBytes"), fs.get("capacityBytes")) if fs else None,
        "pids": _pct(rlimit.get("curproc"), rlimit.get("maxpid")) if rlimit.get("maxpid") else None,
    }

    issues = []
    if not ready:
        issues.append(("error", "Not ready", (conditions.get("Ready") or {}).get("message", "") or "The kubelet stopped reporting"))
    for kind, text in (("MemoryPressure", "Memory pressure: pods may be evicted"), ("DiskPressure", "Disk pressure: pods may be evicted, images garbage-collected"),
                       ("PIDPressure", "Running out of process IDs"), ("NetworkUnavailable", "Network not configured")):
        if (conditions.get(kind) or {}).get("status") == "True":
            issues.append(("error", text, (conditions[kind].get("message") or "")))
    if row["unschedulable"]:
        issues.append(("warning", "Cordoned", "No new pods are scheduled here."))
    percent = row["percent"]
    for key, label in (("cpuRequested", "CPU"), ("memRequested", "Memory")):
        if percent[key] is not None and percent[key] >= 95:
            issues.append(("warning", f"{label} fully reserved ({percent[key]:.0f}% requested)", "New pods that need it won’t fit here."))
    for key, label in (("cpuUsed", "CPU"), ("memUsed", "Memory")):
        if percent[key] is not None and percent[key] >= 90:
            issues.append(("warning", f"{label} busy ({percent[key]:.0f}% of allocatable in use)", "Pods on this node may be throttled or killed."))
    if percent["disk"] is not None and percent["disk"] >= 85:
        issues.append(("error" if percent["disk"] >= 95 else "warning", f"Disk {percent['disk']:.0f}% full", "The kubelet starts evicting pods and deleting images around 85–90%."))
    if percent["pods"] is not None and percent["pods"] >= 95:
        issues.append(("warning", f"Pod slots nearly used ({len(running)}/{alloc_pods})", "The instance type / max-pods setting limits how many pods fit."))
    if percent["pids"] is not None and percent["pids"] >= 90:
        issues.append(("warning", "Process IDs nearly used", f"{rlimit.get('curproc')} of {rlimit.get('maxpid')}"))
    kubelet, plane = _parse_version(row["kubelet"]), _parse_version(control_plane)
    if kubelet and plane and kubelet[1] < plane[1]:
        issues.append(("info", f"kubelet {kubelet[0]}.{kubelet[1]} is behind the control plane ({plane[0]}.{plane[1]})", "Upgrade the node group / AMI to stay within the supported skew."))
    row["issues"] = [{"level": level, "title": title, "detail": text} for level, title, text in issues]
    row["healthy"] = not any(level == "error" for level, _, _ in issues)
    return row


def nodes(context):
    k8s._connection(context)

    def compute():
        items, warnings = k8s._get_list(context, "nodes,pods", "")
        node_items = [item for item in items if item.get("kind") == "Node"]
        pods_by_node = {}
        for pod in items:
            if pod.get("kind") == "Pod" and (pod.get("spec") or {}).get("nodeName"):
                pods_by_node.setdefault(pod["spec"]["nodeName"], []).append(pod)
        usage = _node_metrics(context)
        names = sorted(k8s._meta(item)[0] for item in node_items)
        stats = _all_stats(context, names[:MAX_STATS_NODES])
        control_plane = _server_version(context)
        rows = [_node_row(context, node, pods_by_node.get(k8s._meta(node)[0], []), usage, stats.get(k8s._meta(node)[0]), control_plane)
                for node in node_items]
        rows.sort(key=lambda row: (row["healthy"], not row["issues"], row["group"]["name"], row["name"]))

        def add(key, value):
            return sum(row[key][value] or 0 for row in rows)

        groups = {}
        for row in rows:
            key = (row["group"]["kind"], row["group"]["name"])
            group = groups.setdefault(key, {"kind": key[0], "name": key[1], "nodes": 0, "ready": 0, "instanceTypes": set(), "spot": 0,
                                            "cpuAllocatable": 0, "cpuRequested": 0, "memAllocatable": 0, "memRequested": 0})
            group["nodes"] += 1
            group["ready"] += row["ready"]
            group["spot"] += row["capacityType"] == "spot"
            group["instanceTypes"].add(row["instanceType"])
            group["cpuAllocatable"] += row["cpu"]["allocatable"]
            group["cpuRequested"] += row["cpu"]["requested"]
            group["memAllocatable"] += row["memory"]["allocatable"]
            group["memRequested"] += row["memory"]["requested"]
        has_usage = any(row["cpu"]["used"] is not None for row in rows)
        summary = {
            "nodes": len(rows), "ready": sum(row["ready"] for row in rows), "cordoned": sum(row["unschedulable"] for row in rows),
            "cpu": {"allocatable": add("cpu", "allocatable"), "requested": add("cpu", "requested"), "used": add("cpu", "used") if has_usage else None},
            "memory": {"allocatable": add("memory", "allocatable"), "requested": add("memory", "requested"), "used": add("memory", "used") if has_usage else None},
            "pods": {"allocatable": add("pods", "allocatable"), "running": add("pods", "running")},
            "spot": sum(row["capacityType"] == "spot" for row in rows),
            "zones": _count(row["zone"] for row in rows), "instanceTypes": _count(row["instanceType"] for row in rows),
            "versions": _count(row["kubelet"] for row in rows), "controlPlane": control_plane,
            "groups": [{**group, "instanceTypes": sorted(t for t in group["instanceTypes"] if t)} for group in groups.values()],
            "issues": sum(len(row["issues"]) for row in rows),
        }
        return {"context": context, "summary": summary, "nodes": rows, "metrics": usage is not None,
                "kubeletStats": any(value for value in stats.values()), "statsLimited": len(names) > MAX_STATS_NODES,
                "warnings": warnings, "fetchedAt": datetime.now(timezone.utc).isoformat()}

    return k8s._cached(("nodes", context), compute)


def _count(values):
    counts = {}
    for value in values:
        if value:
            counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: -item[1]))


def node_detail(context, name):
    k8s._connection(context)
    name = k8s._name(name)
    code, out, err = k8s.kubectl(context, "get", "node", name, "-o", "json")
    if code:
        line = k8s._error_line(err)
        if "NotFound" in line or "not found" in line:
            raise k8s.ClusterError(f"Node {name} no longer exists", code="not_found")
        raise k8s._explain(context, line)
    node = json.loads(out)
    items, warnings = k8s._get_list(context, "pods,events", "")
    pods = [item for item in items if item.get("kind") == "Pod" and (item.get("spec") or {}).get("nodeName") == name
            and (item.get("status") or {}).get("phase") not in ("Succeeded", "Failed")]
    usage = k8s._pod_usage(context, "") or {}
    row = _node_row(context, node, pods, _node_metrics(context), _stats(context, name), _server_version(context))
    pod_rows = []
    for pod in pods:
        pod_name, namespace, created = k8s._meta(pod)
        requests = _pod_requests(pod)
        used = usage.get((namespace, pod_name))
        owner_kind, owner = k8s._owner(pod)
        phase = (pod.get("status") or {}).get("phase", "")
        statuses = (pod.get("status") or {}).get("containerStatuses") or []
        pod_rows.append({
            "name": pod_name, "namespace": namespace, "createdAt": created, "phase": phase,
            "ready": f"{sum(1 for s in statuses if s.get('ready'))}/{len(statuses)}", "restarts": sum(s.get("restartCount", 0) for s in statuses),
            "ownerKind": owner_kind, "owner": owner, "daemonSet": owner_kind == "DaemonSet",
            "cpuRequest": round(requests["requests.cpu"]), "memRequest": requests["requests.memory"],
            "cpuLimit": round(requests["limits.cpu"]), "memLimit": requests["limits.memory"],
            "cpuUsed": used[0] if used else None, "memUsed": used[1] if used else None,
        })
    pod_rows.sort(key=lambda p: -(p["cpuUsed"] if p["cpuUsed"] is not None else p["cpuRequest"]))
    events = []
    for item in items:
        involved = item.get("involvedObject") or item.get("regarding") or {}
        if item.get("kind") == "Event" and involved.get("kind") == "Node" and involved.get("name") == name:
            events.append({"type": item.get("type", "Normal"), "reason": item.get("reason", ""), "message": (item.get("message") or "").strip(),
                           "count": item.get("count") or 1, "time": k8s._event_time(item), "kind": "Node", "name": name})
    events.sort(key=lambda event: event["time"], reverse=True)
    images = sorted(((node.get("status") or {}).get("images") or []), key=lambda image: -(image.get("sizeBytes") or 0))
    return {
        **row, "podList": pod_rows, "events": events[:60], "labels": (node.get("metadata") or {}).get("labels") or {},
        "annotations": {key: value for key, value in ((node.get("metadata") or {}).get("annotations") or {}).items() if len(value) < 300},
        "topImages": [{"name": (image.get("names") or ["?"])[-1], "bytes": image.get("sizeBytes")} for image in images[:10]],
        "history": k8s.history(context, "", "Node", name), "warnings": warnings,
    }


def node_action(context, name, action, user=""):
    k8s._connection(context)
    name = k8s._name(name)
    if action == "cordon":
        args, timeout = ["cordon", name], 30
    elif action == "uncordon":
        args, timeout = ["uncordon", name], 30
    elif action == "drain":
        # Leave DaemonSet pods (they'd come back), allow emptyDir data loss, respect PDBs.
        args, timeout = ["drain", name, "--ignore-daemonsets", "--delete-emptydir-data", "--timeout=150s"], 175
    else:
        raise k8s.ClusterError(f"Unknown node action: {action}")
    code, out, err = k8s.kubectl(context, *args, timeout=timeout)
    lines = [line for line in (out + "\n" + err).splitlines() if line.strip()]
    entry = {"time": datetime.now(timezone.utc).isoformat(), "user": user or "unknown", "context": context, "namespace": "",
             "kind": "Node", "name": name, "action": action, "detail": "", "ok": code == 0,
             "result": (lines[-1] if lines else "")[:300]}
    k8s._log_action(entry)
    k8s.clear_cache(context)
    if code:
        line = k8s._error_line(err) or (lines[-1] if lines else "failed")
        if "forbidden" in line.lower():
            raise k8s.ClusterError(f"The cluster refused: {line}. The connection's IAM identity needs write access "
                                   "(for example AmazonEKSClusterAdminPolicy for nodes) — see Access in Cluster connections.", code="forbidden")
        if "cannot evict" in line.lower() or "disruption budget" in line.lower():
            raise k8s.ClusterError(f"Drain stopped: a PodDisruptionBudget blocks evicting a pod. The node stays cordoned. ({line})", code="drain_blocked")
        raise k8s._explain(context, line)
    return {"ok": True, "message": entry["result"], "action": action}
