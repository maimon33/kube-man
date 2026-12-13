"""Edit an object's YAML from the console, with a review step and versions.

  editable(context, ns, kind, name)       cleaned YAML to edit (no status or
                                          server-managed fields) + versions
  review(context, ns, kind, name, text)   server-side dry run: validation
                                          errors, or the diff against live
  apply(context, ns, kind, name, text, user)
                                          kubectl replace; fails if the object
                                          changed since it was opened (its
                                          resourceVersion), saves a version
  versions / version / restore            earlier states, restorable

Versions are kept per object under ~/.kubeman/versions (the last 25), each
with the object before and after the change and who made it.
"""
import difflib
import hashlib
import json
import re
import subprocess
from datetime import datetime, timezone

import yaml

import kubeman_connections as connections
import kubeman_k8s as k8s

VERSIONS_DIR = connections.STATE_DIR / "versions"
MAX_VERSIONS = 25
MAX_YAML = 512 * 1024
EDITABLE = {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "Service", "Ingress", "PersistentVolumeClaim", "Pod", "ReplicaSet"}
DROP_METADATA = ("managedFields", "uid", "creationTimestamp", "generation", "selfLink")


class _Dumper(yaml.SafeDumper):
    pass


def _str(dumper, value):
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _str)


def to_yaml(obj):
    return yaml.dump(obj, Dumper=_Dumper, sort_keys=False, default_flow_style=False, width=4096, allow_unicode=True)


def clean(obj):
    obj = json.loads(json.dumps(obj))
    obj.pop("status", None)
    meta = obj.get("metadata") or {}
    for key in DROP_METADATA:
        meta.pop(key, None)
    annotations = meta.get("annotations") or {}
    annotations.pop("kubectl.kubernetes.io/last-applied-configuration", None)
    if not annotations:
        meta.pop("annotations", None)
    return obj


def _without_version(obj):
    obj = json.loads(json.dumps(obj))
    (obj.get("metadata") or {}).pop("resourceVersion", None)
    return obj


def _kubectl_stdin(context, text, *args, timeout=40):
    command = [connections.KUBECTL_BIN, "--kubeconfig", str(connections.KUBECONFIG_FILE), "--context", context,
               "--request-timeout", f"{timeout - 5}s", *args]
    try:
        result = subprocess.run(command, input=text, capture_output=True, text=True, timeout=timeout, env=connections.base_env())
    except subprocess.TimeoutExpired:
        raise k8s._explain(context, "Timed out waiting for the Kubernetes API", timed_out=True) from None
    return result.returncode, result.stdout, result.stderr


def _target(context, namespace, kind, name):
    k8s._connection(context)
    namespace, kind, name = k8s._namespace(namespace), k8s._kind(kind), k8s._name(name)
    if kind not in EDITABLE:
        raise k8s.ClusterError(f"{kind} can't be edited here")
    if not namespace:
        raise k8s.ClusterError("Pick the object's namespace")
    return namespace, kind, name


def _parse(text, namespace, kind, name):
    if not isinstance(text, str) or not text.strip():
        raise k8s.ClusterError("The YAML is empty")
    if len(text) > MAX_YAML:
        raise k8s.ClusterError("The YAML is too large")
    try:
        docs = [doc for doc in yaml.safe_load_all(text) if doc is not None]
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        where = f" (line {mark.line + 1}, column {mark.column + 1})" if mark else ""
        raise k8s.ClusterError(f"Not valid YAML{where}: {getattr(error, 'problem', None) or error}", code="invalid_yaml") from None
    if len(docs) != 1 or not isinstance(docs[0], dict):
        raise k8s.ClusterError("Edit exactly one object", code="invalid_yaml")
    obj = docs[0]
    meta = obj.get("metadata") or {}
    if obj.get("kind") != kind or meta.get("name") != name or meta.get("namespace", namespace) != namespace:
        raise k8s.ClusterError(f"Kind, name and namespace must stay {kind} {namespace}/{name}", code="identity_changed")
    meta["namespace"] = namespace
    return obj


def _diff(before, after, before_label="live", after_label="edited"):
    lines = list(difflib.unified_diff(to_yaml(before).splitlines(), to_yaml(after).splitlines(), before_label, after_label, lineterm="", n=3))
    added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
    return "\n".join(lines), added, removed


def _kube_error(context, err, out=""):
    line = k8s._error_line(err) or (out.strip().splitlines() or ["failed"])[-1]
    lowered = line.lower()
    if "the object has been modified" in lowered or "conflict" in lowered:
        return k8s.ClusterError("Someone changed this object after you opened it. Reload it, then make your edit again.", code="conflict")
    if "forbidden" in lowered and "is forbidden" in lowered and "cannot" in lowered:
        return k8s.ClusterError(f"The cluster refused: {line}. The connection's IAM identity needs write access "
                                "(for example AmazonEKSEditPolicy) — see Access in Cluster connections.", code="forbidden")
    if "is invalid" in lowered or "error validating" in lowered or "unknown field" in lowered or "admission webhook" in lowered:
        return k8s.ClusterError(line, code="rejected")
    return k8s._explain(context, line)


# ---------------------------------------------------------------- versions ---

def _dir(context, namespace, kind, name):
    slug = re.sub(r"[^A-Za-z0-9_.-]", "_", context)
    return VERSIONS_DIR / slug / namespace / kind / name


def _save_version(context, namespace, kind, name, before, after, user, action):
    folder = _dir(context, namespace, kind, name)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc)
    version_id = f"{stamp:%Y%m%dT%H%M%S}{stamp.microsecond // 1000:03d}-{hashlib.sha1(json.dumps(after, sort_keys=True).encode()).hexdigest()[:6]}"
    _, added, removed = _diff(_without_version(before), _without_version(after))
    (folder / f"{version_id}.json").write_text(json.dumps({
        "id": version_id, "at": stamp.isoformat(), "user": user or "unknown", "action": action,
        "added": added, "removed": removed, "before": before, "after": after,
    }))
    for old in sorted(folder.glob("*.json"))[:-MAX_VERSIONS]:
        old.unlink(missing_ok=True)
    return version_id


def versions(context, namespace, kind, name):
    namespace, kind, name = _target(context, namespace, kind, name)
    rows = []
    for path in sorted(_dir(context, namespace, kind, name).glob("*.json"), reverse=True):
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        rows.append({key: data.get(key) for key in ("id", "at", "user", "action", "added", "removed")})
    return rows


def version(context, namespace, kind, name, version_id):
    namespace, kind, name = _target(context, namespace, kind, name)
    if not re.fullmatch(r"\d{8}T\d{9}-[0-9a-f]{6}", version_id or ""):
        raise k8s.ClusterError("Unknown version")
    path = _dir(context, namespace, kind, name) / f"{version_id}.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        raise k8s.ClusterError("That version is no longer kept") from None
    diff, _, _ = _diff(_without_version(data["before"]), _without_version(data["after"]), "before", "after")
    return {**{key: data.get(key) for key in ("id", "at", "user", "action", "added", "removed")},
            "before": to_yaml(_without_version(data["before"])), "after": to_yaml(_without_version(data["after"])), "diff": diff}


# ------------------------------------------------------------------- edit ---

def editable(context, namespace, kind, name):
    namespace, kind, name = _target(context, namespace, kind, name)
    live = clean(k8s._get_one(context, namespace, kind, name))
    return {"kind": kind, "name": name, "namespace": namespace, "yaml": to_yaml(live),
            "resourceVersion": (live.get("metadata") or {}).get("resourceVersion", ""),
            "versions": versions(context, namespace, kind, name)}


def review(context, namespace, kind, name, text):
    """Validate on the server (dry run) and diff against what is live now."""
    namespace, kind, name = _target(context, namespace, kind, name)
    edited = _parse(text, namespace, kind, name)
    live = clean(k8s._get_one(context, namespace, kind, name))
    code, out, err = _kubectl_stdin(context, json.dumps(edited), "replace", "--dry-run=server", "-o", "json", "-f", "-")
    if code:
        raise _kube_error(context, err, out)
    result = clean(json.loads(out))
    diff, added, removed = _diff(_without_version(live), _without_version(result))
    return {"diff": diff, "added": added, "removed": removed, "changed": bool(added or removed)}


def apply(context, namespace, kind, name, text, user="", action="edit"):
    namespace, kind, name = _target(context, namespace, kind, name)
    edited = _parse(text, namespace, kind, name)
    live = clean(k8s._get_one(context, namespace, kind, name))
    code, out, err = _kubectl_stdin(context, json.dumps(edited), "replace", "-o", "json", "-f", "-")
    entry = {"time": datetime.now(timezone.utc).isoformat(), "user": user or "unknown", "context": context, "namespace": namespace,
             "kind": kind, "name": name, "action": action, "detail": "", "ok": code == 0, "result": ""}
    if code:
        error = _kube_error(context, err, out)
        entry["result"] = str(error)[:300]
        k8s._log_action(entry)
        raise error
    result = clean(json.loads(out))
    diff, added, removed = _diff(_without_version(live), _without_version(result))
    version_id = _save_version(context, namespace, kind, name, live, result, user, action)
    entry.update({"detail": f"+{added} −{removed}", "result": f"{kind.lower()}/{name} replaced (version {version_id})"})
    k8s._log_action(entry)
    k8s.clear_cache(context)
    return {"ok": True, "diff": diff, "added": added, "removed": removed, "version": version_id,
            "resourceVersion": (result.get("metadata") or {}).get("resourceVersion", ""), "message": entry["result"]}


def restore(context, namespace, kind, name, version_id, side="before", user=""):
    """Put the object back to how it was before (or after) a saved change."""
    data = version(context, namespace, kind, name, version_id)
    namespace, kind, name = _target(context, namespace, kind, name)
    target = yaml.safe_load(data["before" if side == "before" else "after"])
    live = k8s._get_one(context, namespace, kind, name)
    target.setdefault("metadata", {})["resourceVersion"] = (live.get("metadata") or {}).get("resourceVersion", "")
    return apply(context, namespace, kind, name, to_yaml(target), user, action="restore")
