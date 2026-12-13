"""Resource flow for the console: how traffic enters a cluster and what its
workloads depend on, built from objects kubectl already returns.

  build(items, direction, hide_system)  -> {columns, nodes, edges, namespaces, …}

Inbound:  Ingress / LoadBalancer → Service → workload (by selector against the
          workload's pod template, so scaled-to-zero workloads still connect).
Outbound: workload → PVC (EBS/EFS), in-cluster services it calls, and AWS or
          external endpoints found in its environment: literal env values,
          ConfigMap keys it reads (env, envFrom, mounted files) and
          ExternalName services. Secret values are never read; secret
          references are only counted.

Pure functions, no kubectl: kubeman_k8s.flow() fetches and calls build().
"""
import re
from urllib.parse import urlparse

MAX_NODES = 150
SYSTEM_NAMESPACES = {"kube-system", "kube-public", "kube-node-lease"}
SYSTEM_PREFIXES = ("amazon-", "aws-observability")
CONTROLLERS = ("Deployment", "StatefulSet", "DaemonSet", "CronJob", "Job")

# Column sets per direction; nodes carry a column index into these.
COLUMNS = {
    "all": ["Entry", "Service", "Workload", "Depends on"],
    "inbound": ["Entry", "Service", "Workload"],
    "outbound": ["Workload", "Calls in-cluster", "AWS & external", "Storage"],
}

# AWS endpoint detectors: (type, regex, group with the resource name).
_AWS = [
    ("RDS", re.compile(r"\b([a-z0-9][a-z0-9-]*)\.(?:cluster-(?:ro-|custom-)?|proxy-)?[a-z0-9]+\.[a-z0-9-]+\.rds\.amazonaws\.com\b", re.I), 1),
    ("DocumentDB", re.compile(r"\b([a-z0-9][a-z0-9-]*)\.(?:cluster-(?:ro-)?)?[a-z0-9]+\.[a-z0-9-]+\.docdb\.amazonaws\.com\b", re.I), 1),
    ("ElastiCache", re.compile(r"\b(?:(?:master|replica|clustercfg)\.)?([a-z0-9][a-z0-9-]*)\.[a-z0-9.-]*\.cache\.amazonaws\.com\b", re.I), 1),
    ("MemoryDB", re.compile(r"\b(?:clustercfg\.)?([a-z0-9][a-z0-9-]*)\.[a-z0-9.-]*\.memorydb\.[a-z0-9-]+\.amazonaws\.com\b", re.I), 1),
    ("SQS", re.compile(r"https?://(?:sqs\.[a-z0-9-]+|[a-z0-9-]+\.queue)\.amazonaws\.com/\d{12}/([A-Za-z0-9_.-]+)", re.I), 1),
    ("SQS", re.compile(r"\barn:aws[\w-]*:sqs:[a-z0-9-]+:\d{12}:([A-Za-z0-9_.-]+)"), 1),
    ("SNS", re.compile(r"\barn:aws[\w-]*:sns:[a-z0-9-]+:\d{12}:([A-Za-z0-9_.-]+)"), 1),
    ("DynamoDB", re.compile(r"\barn:aws[\w-]*:dynamodb:[a-z0-9-]+:\d{12}:table/([A-Za-z0-9_.-]+)"), 1),
    ("S3", re.compile(r"\bs3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])"), 1),
    ("S3", re.compile(r"\barn:aws[\w-]*:s3:::([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])"), 1),
    ("S3", re.compile(r"\b([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])\.s3[.-](?:[a-z0-9-]+\.)?amazonaws\.com\b"), 1),
    ("OpenSearch", re.compile(r"\b(?:search|vpc)-([a-z0-9-]+?)-[a-z0-9]{20,}\.[a-z0-9-]+\.es\.amazonaws\.com\b", re.I), 1),
    ("MSK", re.compile(r"\bb-\d+\.([a-z0-9-]+)\.[a-z0-9]+\.c\d+\.kafka(?:-serverless)?\.[a-z0-9-]+\.amazonaws\.com\b", re.I), 1),
    ("Secrets Manager", re.compile(r"\barn:aws[\w-]*:secretsmanager:[a-z0-9-]+:\d{12}:secret:([A-Za-z0-9/_+=.@-]+)"), 1),
    ("Kinesis", re.compile(r"\barn:aws[\w-]*:kinesis:[a-z0-9-]+:\d{12}:stream/([A-Za-z0-9_.-]+)"), 1),
    ("EventBridge", re.compile(r"\barn:aws[\w-]*:events:[a-z0-9-]+:\d{12}:event-bus/([A-Za-z0-9_.-]+)"), 1),
    ("Lambda", re.compile(r"\barn:aws[\w-]*:lambda:[a-z0-9-]+:\d{12}:function:([A-Za-z0-9_-]+)"), 1),
]
# A value under one of these keys is a resource name even without an ARN/URL.
_NAMED_KEYS = [
    ("S3", re.compile(r"(?:^|_)(?:S3_)?BUCKET(?:_NAME)?$", re.I)),
    ("DynamoDB", re.compile(r"DYNAMO(?:DB)?_?TABLE(?:_NAME)?$", re.I)),
    ("SQS", re.compile(r"SQS_?QUEUE(?:_NAME)?$", re.I)),
]
_NAME_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,62}$")
_HOSTY_KEY = re.compile(r"(HOST|HOSTNAME|ADDR|ADDRESS|URL|URI|ENDPOINT|SERVICE|SERVER|DSN|BROKERS?)$", re.I)
_URL = re.compile(r"\b(?:https?|grpcs?|wss?|amqps?|redis|rediss|mongodb(?:\+srv)?|postgres(?:ql)?|mysql|nats|kafka)://[^\s\"'<>,;]+", re.I)
_SVC_DNS = re.compile(r"\b([a-z0-9][a-z0-9-]{0,62})\.([a-z0-9][a-z0-9-]{0,62})\.svc(?:\.cluster\.local)?\b")
_PROVISIONERS = {"ebs.csi.aws.com": "EBS", "kubernetes.io/aws-ebs": "EBS", "efs.csi.aws.com": "EFS",
                 "fsx.csi.aws.com": "FSx", "s3.csi.aws.com": "S3 mount"}


def is_system(namespace):
    return namespace in SYSTEM_NAMESPACES or namespace.startswith(SYSTEM_PREFIXES)


def _meta(item):
    meta = item.get("metadata") or {}
    return meta.get("name", ""), meta.get("namespace", "")


def _owner(item):
    owners = (item.get("metadata") or {}).get("ownerReferences") or []
    controller = next((owner for owner in owners if owner.get("controller")), owners[0] if owners else None)
    return (controller.get("kind", ""), controller.get("name", "")) if controller else ("", "")


def _template(item):
    """(pod spec, pod labels) of a workload, or of a bare pod."""
    spec = item.get("spec") or {}
    if item.get("kind") == "Pod":
        return spec, (item.get("metadata") or {}).get("labels") or {}
    if item.get("kind") == "CronJob":
        spec = ((spec.get("jobTemplate") or {}).get("spec")) or {}
    template = spec.get("template") or {}
    return template.get("spec") or {}, (template.get("metadata") or {}).get("labels") or {}


def _workload_state(item):
    kind, spec, status = item.get("kind"), item.get("spec") or {}, item.get("status") or {}
    if kind == "DaemonSet":
        desired, ready = status.get("desiredNumberScheduled", 0), status.get("numberReady", 0)
    elif kind in ("Deployment", "StatefulSet"):
        desired, ready = spec.get("replicas", 1), status.get("readyReplicas", 0)
    elif kind == "Job":
        if status.get("failed") and not status.get("succeeded"):
            return False, f"failed ×{status['failed']}"
        return True, "complete" if status.get("succeeded") else "running"
    elif kind == "CronJob":
        suspended = spec.get("suspend")
        return True, f"{spec.get('schedule', '')}{' · suspended' if suspended else ''}"
    else:  # bare Pod
        phase = status.get("phase", "Unknown")
        statuses = status.get("containerStatuses") or []
        return phase == "Succeeded" or (phase == "Running" and all(s.get("ready") for s in statuses)), phase
    return ready >= desired, f"{ready}/{desired} ready"


def _selects(selector, labels):
    return bool(selector) and all(labels.get(key) == value for key, value in selector.items())


def _host(value):
    value = value.strip()
    if "://" in value:
        try:
            return (urlparse(value).hostname or "").lower()
        except ValueError:
            return ""
    return value.split("/")[0].rsplit(":", 1)[0].lower() if re.match(r"^[A-Za-z0-9.-]+(:\d+)?(/.*)?$", value) else ""


def detect(key, value, services_in_ns, namespace):
    """Dependencies in one environment value: [(type, name, detail)].
    type "Service" names an in-cluster service as "namespace/name"."""
    found = []
    if not value or len(value) > 20000:
        return found
    for kind, pattern, group in _AWS:
        for match in pattern.finditer(value):
            name = match.group(group)
            if kind == "Secrets Manager":
                name = re.sub(r"-[A-Za-z0-9]{6}$", "", name)  # the random suffix AWS appends
            found.append((kind, name, match.group(0)[:120]))
    if not found:
        for kind, pattern in _NAMED_KEYS:
            if pattern.search(key or "") and _NAME_VALUE.match(value.strip()):
                found.append((kind, value.strip(), f"{key}={value.strip()}"))
    for match in _SVC_DNS.finditer(value):
        found.append(("Service", f"{match.group(2)}/{match.group(1)}", match.group(0)))
    candidates = [match.group(0) for match in _URL.finditer(value)] or ([value] if _HOSTY_KEY.search(key or "") else [])
    for candidate in candidates:
        host = _host(candidate)
        if not host or host.endswith(".amazonaws.com") or ".svc" in host:
            continue
        if host in services_in_ns:
            found.append(("Service", f"{namespace}/{host}", candidate[:120]))
        elif re.search(r"\.[a-z]{2,}$", host) and not host.endswith((".local", ".internal", ".localdomain")):
            found.append(("External", host, candidate[:120]))
    return found


def _env_sources(pod_spec, configmaps, namespace):
    """(key, value) pairs a pod template can see, and how many secret refs it has."""
    pairs, secret_refs = [], 0
    for container in (pod_spec.get("containers") or []) + (pod_spec.get("initContainers") or []):
        for env in container.get("env") or []:
            if "value" in env:
                pairs.append((env.get("name", ""), str(env.get("value") or "")))
            ref = (env.get("valueFrom") or {})
            if ref.get("configMapKeyRef"):
                data = configmaps.get((namespace, ref["configMapKeyRef"].get("name", "")), {})
                key = ref["configMapKeyRef"].get("key", "")
                if key in data:
                    pairs.append((env.get("name", ""), str(data[key])))
            if ref.get("secretKeyRef"):
                secret_refs += 1
        for source in container.get("envFrom") or []:
            if source.get("configMapRef"):
                pairs += list(configmaps.get((namespace, source["configMapRef"].get("name", "")), {}).items())
            if source.get("secretRef"):
                secret_refs += 1
    for volume in pod_spec.get("volumes") or []:
        if volume.get("configMap"):
            pairs += list(configmaps.get((namespace, volume["configMap"].get("name", "")), {}).items())
        if volume.get("secret"):
            secret_refs += 1
        for source in (volume.get("projected") or {}).get("sources") or []:
            if source.get("configMap"):
                pairs += list(configmaps.get((namespace, source["configMap"].get("name", "")), {}).items())
    return pairs, secret_refs


def _size(value):
    return str(value or "").replace("Gi", " GiB").replace("Mi", " MiB").replace("Ti", " TiB")


def build(items, direction="all", hide_system=True, namespace=""):
    direction = direction if direction in COLUMNS else "all"
    by_kind = {}
    for item in items:
        by_kind.setdefault(item.get("kind", ""), []).append(item)
    keep_ns = (lambda ns: True) if namespace or not hide_system else (lambda ns: not is_system(ns))
    all_namespaces = sorted({_meta(item)[1] for item in items if _meta(item)[1]})

    configmaps = {(ns, name): (item.get("data") or {}) for item in by_kind.get("ConfigMap", []) for name, ns in [_meta(item)]}
    service_accounts = {(ns, name): ((item.get("metadata") or {}).get("annotations") or {}).get("eks.amazonaws.com/role-arn", "")
                        for item in by_kind.get("ServiceAccount", []) for name, ns in [_meta(item)]}
    pvcs = {(ns, name): item for item in by_kind.get("PersistentVolumeClaim", []) for name, ns in [_meta(item)]}
    hpas = {}
    for item in by_kind.get("HorizontalPodAutoscaler", []):
        target = (item.get("spec") or {}).get("scaleTargetRef") or {}
        hpas[(_meta(item)[1], target.get("kind", ""), target.get("name", ""))] = item

    # Workloads: controllers plus pods that no tracked controller owns.
    replica_owner = {(_meta(rs)[1], _meta(rs)[0]): _owner(rs) for rs in by_kind.get("ReplicaSet", [])}
    job_owner = {(_meta(job)[1], _meta(job)[0]): _owner(job) for job in by_kind.get("Job", [])}
    workloads = []
    for kind in CONTROLLERS:
        for item in by_kind.get(kind, []):
            if kind == "Job" and _owner(item)[0] == "CronJob":
                continue
            workloads.append(item)
    tracked = {(item.get("kind"), _meta(item)[1], _meta(item)[0]) for item in workloads}
    pods_by_owner = {}
    for pod in by_kind.get("Pod", []):
        name, ns = _meta(pod)
        kind, owner = _owner(pod)
        if kind == "ReplicaSet":
            kind, owner = replica_owner.get((ns, owner), (kind, owner))
        elif kind == "Job" and job_owner.get((ns, owner), ("", ""))[0] == "CronJob":
            kind, owner = job_owner[(ns, owner)]
        if (kind, ns, owner) in tracked:
            pods_by_owner.setdefault((kind, ns, owner), []).append(pod)
        else:
            workloads.append(pod)

    nodes, edges = {}, {}

    def add(node_id, **fields):
        node = nodes.setdefault(node_id, {"id": node_id, "issues": [], "badges": [], "healthy": True, "detail": "", **fields})
        return node

    def link(a, b, kind, label=""):
        edges.setdefault((a, b), {"from": a, "to": b, "kind": kind, "label": label})

    services = [item for item in by_kind.get("Service", []) if keep_ns(_meta(item)[1])]
    service_names = {}
    for item in services:
        name, ns = _meta(item)
        service_names.setdefault(ns, set()).add(name)

    workload_ids = {}
    for item in workloads:
        name, ns = _meta(item)
        if not keep_ns(ns):
            continue
        kind = item.get("kind")
        healthy, detail = _workload_state(item)
        node = add(f"{kind}/{ns}/{name}", kind=kind, type=kind, name=name, namespace=ns, role="workload", healthy=healthy, detail=detail)
        pod_spec, labels = _template(item)
        node["_labels"] = labels
        if not healthy:
            node["issues"].append(f"Not ready: {detail}")
        hpa = hpas.get((ns, kind, name))
        if hpa:
            spec, status = hpa.get("spec") or {}, hpa.get("status") or {}
            node["badges"].append(f"HPA {spec.get('minReplicas', 1)}–{spec.get('maxReplicas')}")
            if status.get("currentReplicas") and status.get("currentReplicas") >= spec.get("maxReplicas", 10 ** 9):
                node["issues"].append("Autoscaler is at its maximum")
        role = service_accounts.get((ns, pod_spec.get("serviceAccountName") or "default"))
        if role:
            node["badges"].append(f"IAM {role.rsplit('/', 1)[-1]}")
            node["iamRole"] = role
        workload_ids[(ns, kind, name)] = node["id"]

        # Storage
        claims = [v["persistentVolumeClaim"]["claimName"] for v in pod_spec.get("volumes") or [] if v.get("persistentVolumeClaim")]
        for claim in claims:
            pvc = pvcs.get((ns, claim))
            _add_pvc(add, link, node["id"], ns, claim, [pvc] if pvc else [], missing=pvc is None)
        for template in (item.get("spec") or {}).get("volumeClaimTemplates") or [] if kind == "StatefulSet" else []:
            prefix = f"{_meta(template)[0]}-{name}-"
            matched = [pvc for (pvc_ns, pvc_name), pvc in pvcs.items() if pvc_ns == ns and pvc_name.startswith(prefix)]
            _add_pvc(add, link, node["id"], ns, f"{_meta(template)[0]}-{name}-*", matched, template=template)

        # Environment
        pairs, secret_refs = _env_sources(pod_spec, configmaps, ns)
        if secret_refs:
            node["badges"].append(f"{secret_refs} secret ref{'s' if secret_refs > 1 else ''}")
        for key, value in pairs:
            for dep_type, dep_name, evidence in detect(key, value, service_names.get(ns, set()), ns):
                if dep_type == "Service":
                    dep_ns, dep_svc = dep_name.split("/", 1)
                    if dep_svc not in service_names.get(dep_ns, set()):
                        continue
                    link(node["id"], f"Service/{dep_ns}/{dep_svc}", "calls", key)
                    continue
                dep_id = f"{dep_type}/{dep_name}"
                dep = add(dep_id, kind=dep_type, type=dep_type, name=dep_name, namespace="", role="external", detail=evidence)
                dep.setdefault("_seenBy", set()).add(key)
                link(node["id"], dep_id, "uses", key)

    entries = []
    for item in services:
        name, ns = _meta(item)
        spec = item.get("spec") or {}
        stype = spec.get("type", "ClusterIP")
        selector = spec.get("selector") or {}
        node = add(f"Service/{ns}/{name}", kind="Service", type="Service", name=name, namespace=ns, role="service",
                   detail=stype if stype != "ClusterIP" else ", ".join(str(p.get("port")) for p in spec.get("ports") or [])[:30])
        if stype == "ExternalName":
            host = spec.get("externalName", "")
            deps = detect("HOST", host, set(), ns) or [("External", host, host)]
            for dep_type, dep_name, evidence in deps:
                dep_id = f"{dep_type}/{dep_name}"
                add(dep_id, kind=dep_type, type=dep_type, name=dep_name, namespace="", role="external", detail=evidence)
                link(node["id"], dep_id, "uses", "ExternalName")
            node["detail"] = f"ExternalName → {host}"[:40]
            continue
        targets = [wid for (wns, _, _), wid in workload_ids.items() if wns == ns and _selects(selector, nodes[wid]["_labels"])]
        for wid in targets:
            link(node["id"], wid, "traffic")
        if selector and not targets:
            node["healthy"] = False
            node["issues"].append("Selector matches no workload: no endpoints")
        elif targets and not any(nodes[wid]["healthy"] for wid in targets):
            node["healthy"] = False
            node["issues"].append("No ready backends")
        if stype in ("LoadBalancer", "NodePort"):
            lb = ((item.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []
            address = ", ".join(entry.get("hostname") or entry.get("ip") or "" for entry in lb).strip(", ")
            annotations = (item.get("metadata") or {}).get("annotations") or {}
            lb_type = annotations.get("service.beta.kubernetes.io/aws-load-balancer-type", "")
            if stype == "NodePort":
                flavor = "NodePort"
            elif lb_type in ("nlb", "external", "nlb-ip") or "service.beta.kubernetes.io/aws-load-balancer-nlb-target-type" in annotations:
                flavor = "NLB"
            else:
                flavor = "Classic ELB" if (item.get("spec") or {}).get("loadBalancerClass") is None else "LoadBalancer"
            entry = add(f"LoadBalancer/{ns}/{name}", kind=stype, type="LoadBalancer", name=name, namespace=ns, role="entry",
                        detail=address or ("pending address" if stype == "LoadBalancer" else "node ports"))
            entry["badges"].append(flavor)
            if stype == "LoadBalancer" and not address:
                entry["healthy"] = False
                entry["issues"].append("Load balancer has no address yet")
            link(entry["id"], node["id"], "traffic")
            entries.append(entry["id"])

    for item in by_kind.get("Ingress", []):
        name, ns = _meta(item)
        if not keep_ns(ns):
            continue
        spec = item.get("spec") or {}
        lb = ((item.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []
        hosts = [rule.get("host") for rule in spec.get("rules") or [] if rule.get("host")]
        node = add(f"Ingress/{ns}/{name}", kind="Ingress", type="Ingress", name=name, namespace=ns, role="entry",
                   detail=", ".join(hosts[:2]) or "any host")
        if spec.get("ingressClassName"):
            node["badges"].append(spec["ingressClassName"])
        if not lb:
            node["issues"].append("No address assigned yet")
        routes = []
        default = ((spec.get("defaultBackend") or {}).get("service") or {}).get("name")
        if default:
            routes.append((default, "default"))
        for rule in spec.get("rules") or []:
            for path in (rule.get("http") or {}).get("paths") or []:
                backend = ((path.get("backend") or {}).get("service") or {}).get("name")
                if backend:
                    routes.append((backend, f"{rule.get('host', '')}{path.get('path', '/')}"))
        for backend, label in routes:
            target = f"Service/{ns}/{backend}"
            if target in nodes:
                link(node["id"], target, "traffic", label)
            else:
                node["healthy"] = False
                node["issues"].append(f"Backend service “{backend}” does not exist")
        entries.append(node["id"])

    # A workload "calling" a service that already routes to it is itself.
    for key in [key for key, edge in edges.items() if edge["kind"] == "calls" and (edge["to"], edge["from"]) in edges]:
        del edges[key]
    return _layout(nodes, edges, direction, all_namespaces, hide_system and not namespace)


def _add_pvc(add, link, workload_id, ns, label, claims, missing=False, template=None):
    node = add(f"PVC/{ns}/{label}", kind="PersistentVolumeClaim", type="PVC", name=label, namespace=ns, role="storage")
    if missing:
        node["healthy"] = False
        node["issues"].append("Claim does not exist")
    elif not claims and template is not None:
        node["detail"] = f"template · {_size(((template.get('spec') or {}).get('resources') or {}).get('requests', {}).get('storage'))}"
    else:
        phases = [((claim.get("status") or {}).get("phase") or "Unknown") for claim in claims]
        first = claims[0]
        annotations = (first.get("metadata") or {}).get("annotations") or {}
        provisioner = annotations.get("volume.kubernetes.io/storage-provisioner") or annotations.get("volume.beta.kubernetes.io/storage-provisioner", "")
        backend = _PROVISIONERS.get(provisioner, "")
        capacity = _size(((first.get("status") or {}).get("capacity") or {}).get("storage")
                         or (((first.get("spec") or {}).get("resources") or {}).get("requests") or {}).get("storage"))
        parts = [backend, capacity, (first.get("spec") or {}).get("storageClassName", "")]
        if len(claims) > 1:
            parts.insert(0, f"×{len(claims)}")
        node["detail"] = " · ".join(part for part in parts if part)
        if backend:
            node["badges"].append(backend)
        pending = [phase for phase in phases if phase != "Bound"]
        if pending:
            node["healthy"] = False
            node["issues"].append(f"{len(pending)} claim(s) not bound ({pending[0]})")
    link(workload_id, node["id"], "storage")


def _layout(nodes, edges, direction, namespaces, hid_system):
    """Pick the nodes and edges for the direction and assign columns."""
    edge_list = list(edges.values())
    by_role = lambda role: [node_id for node_id, node in nodes.items() if node["role"] == role]  # noqa: E731
    if direction == "inbound":
        keep = set(by_role("entry")) | set(by_role("service"))
        keep |= {edge["to"] for edge in edge_list if edge["kind"] == "traffic" and edge["from"] in keep}
        chosen = [edge for edge in edge_list if edge["kind"] == "traffic" and edge["from"] in keep and edge["to"] in keep]
        column = {"entry": 0, "service": 1, "workload": 2}
    elif direction == "outbound":
        chosen = [edge for edge in edge_list if edge["kind"] in ("calls", "uses", "storage")
                  and nodes[edge["from"]]["role"] == "workload"]
        called = {edge["to"] for edge in chosen if edge["kind"] == "calls"}
        chosen += [edge for edge in edge_list if edge["kind"] == "uses" and edge["from"] in called]  # ExternalName targets
        keep = {edge["from"] for edge in chosen} | {edge["to"] for edge in chosen}
        column = {"workload": 0, "service": 1, "external": 2, "storage": 3}
    else:
        chosen = edge_list
        keep = set(nodes)
        column = {"entry": 0, "service": 1, "workload": 2, "external": 3, "storage": 3}

    # Large graphs: problems and connected nodes first.
    truncated = len(keep) > MAX_NODES
    if truncated:
        degree = {}
        for edge in chosen:
            degree[edge["from"]] = degree.get(edge["from"], 0) + 1
            degree[edge["to"]] = degree.get(edge["to"], 0) + 1
        ranked = sorted(keep, key=lambda node_id: (nodes[node_id]["healthy"], -degree.get(node_id, 0), node_id))
        keep = set(ranked[:MAX_NODES])
        chosen = [edge for edge in chosen if edge["from"] in keep and edge["to"] in keep]

    order = {"entry": 0, "service": 1, "workload": 2, "external": 3, "storage": 4}
    out = []
    for node_id in sorted(keep, key=lambda n: (order[nodes[n]["role"]], nodes[n]["namespace"], nodes[n]["type"], nodes[n]["name"])):
        node = {key: value for key, value in nodes[node_id].items() if not key.startswith("_")}
        node["column"] = column[node["role"]]
        node["healthy"] = node["healthy"] and not any("not exist" in issue or "no endpoints" in issue for issue in node["issues"])
        out.append(node)
    issues = sum(1 for node in out if node["issues"])
    return {
        "direction": direction, "columns": COLUMNS[direction], "nodes": out,
        "edges": sorted(chosen, key=lambda edge: (edge["from"], edge["to"])),
        "namespaces": namespaces, "hiddenSystem": hid_system, "truncated": truncated, "issues": issues,
        "dependencies": sorted({node["type"] for node in out if node["role"] == "external"}),
    }
