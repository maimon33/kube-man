#!/usr/bin/env python3
import json
import os
import socket
import subprocess
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import kubeman_audit as audit_log
import kubeman_awsdeps as awsdeps
import kubeman_connections as connections
import kubeman_edit as edit
import kubeman_k8s as k8s
import kubeman_nodes as nodes

STORE = Path.home() / ".kubeman" / "aws-clusters.json"
TUNNELS = connections.TunnelManager()


def aws(env, *args):
    command = ["aws", *args, "--output", "json", "--no-cli-pager"]
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=45)
    if result.returncode:
        message = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "AWS request failed"
        raise RuntimeError(message)
    return json.loads(result.stdout or "{}")


def role_name(arn):
    return arn.rsplit("/", 1)[-1] if arn else "Unknown role"


def endpoint_ips(endpoint):
    try:
        host = urlparse(endpoint).hostname
        return sorted({item[4][0] for item in socket.getaddrinfo(host, 443)}) if host else []
    except OSError:
        return []


def build_environment(payload):
    env = os.environ.copy()
    region = payload.get("region") or "us-east-1"
    env["AWS_DEFAULT_REGION"] = region
    env["AWS_REGION"] = region
    access_key = payload.get("accessKeyId", "").strip()
    secret_key = payload.get("secretAccessKey", "").strip()
    session_token = payload.get("sessionToken", "").strip()
    if str(payload.get("credentials") or "").strip():
        # Pasted credentials text box (export lines, credentials block or STS JSON).
        parsed = connections.parse_credentials(payload["credentials"])
        access_key, secret_key, session_token = parsed["accessKeyId"], parsed["secretAccessKey"], parsed["sessionToken"]
    profile = payload.get("profile", "").strip()
    credential_id = str(payload.get("credentialId") or "").strip()
    if credential_id:
        # A saved credential set (Administration → AWS credentials).
        if not connections.get_credset(credential_id):
            raise ValueError("Those saved credentials no longer exist")
        env["AWS_SHARED_CREDENTIALS_FILE"] = str(connections.AWS_CREDENTIALS_FILE)
        profile = connections.credset_profile(credential_id)
        access_key = secret_key = ""
    if access_key and secret_key:
        env["AWS_ACCESS_KEY_ID"] = access_key
        env["AWS_SECRET_ACCESS_KEY"] = secret_key
        env.pop("AWS_PROFILE", None)
        if session_token:
            env["AWS_SESSION_TOKEN"] = session_token
    elif profile:
        env["AWS_PROFILE"] = profile

    requested_role = payload.get("roleArn", "").strip()
    if requested_role:
        assumed = aws(
            env,
            "sts", "assume-role",
            "--role-arn", requested_role,
            "--role-session-name", "kubeman-cluster-discovery",
        )["Credentials"]
        env["AWS_ACCESS_KEY_ID"] = assumed["AccessKeyId"]
        env["AWS_SECRET_ACCESS_KEY"] = assumed["SecretAccessKey"]
        env["AWS_SESSION_TOKEN"] = assumed["SessionToken"]
        env.pop("AWS_PROFILE", None)
    return env, region


def discover(payload):
    env, requested_region = build_environment(payload)
    identity = aws(env, "sts", "get-caller-identity")
    assigned_role = identity.get("Arn", "")
    if requested_region == "all":
        region_rows = aws(env, "ec2", "describe-regions", "--all-regions").get("Regions", [])
        regions = [row["RegionName"] for row in region_rows if row.get("OptInStatus") in ("opt-in-not-required", "opted-in")]
    else:
        regions = [requested_region]

    clusters = []
    for region in regions:
        region_env = env.copy()
        region_env["AWS_DEFAULT_REGION"] = region
        region_env["AWS_REGION"] = region
        try:
            names = aws(region_env, "eks", "list-clusters").get("clusters", [])
        except RuntimeError:
            if requested_region == "all":
                continue
            raise
        for name in names:
            cluster = aws(region_env, "eks", "describe-cluster", "--name", name).get("cluster", {})
            vpc_config = cluster.get("resourcesVpcConfig", {})
            subnet_ids = vpc_config.get("subnetIds", [])
            security_group_ids = list(dict.fromkeys(
                ([vpc_config.get("clusterSecurityGroupId")] if vpc_config.get("clusterSecurityGroupId") else [])
                + vpc_config.get("securityGroupIds", [])
            ))
            subnet_rows = aws(region_env, "ec2", "describe-subnets", "--subnet-ids", *subnet_ids).get("Subnets", []) if subnet_ids else []
            security_rows = aws(region_env, "ec2", "describe-security-groups", "--group-ids", *security_group_ids).get("SecurityGroups", []) if security_group_ids else []
            vpc_id = vpc_config.get("vpcId", "")
            vpc_rows = aws(region_env, "ec2", "describe-vpcs", "--vpc-ids", vpc_id).get("Vpcs", []) if vpc_id else []
            endpoint = cluster.get("endpoint", "")
            clusters.append({
                "name": name,
                "region": region,
                "status": cluster.get("status", "UNKNOWN"),
                "version": cluster.get("version", ""),
                "platformVersion": cluster.get("platformVersion", ""),
                "createdAt": cluster.get("createdAt", ""),
                "endpoint": endpoint,
                "endpointIps": endpoint_ips(endpoint),
                "assignedRoleArn": assigned_role,
                "assignedRoleName": role_name(assigned_role),
                "clusterServiceRoleArn": cluster.get("roleArn", ""),
                "accountId": identity.get("Account", ""),
                "vpc": vpc_rows[0] if vpc_rows else {"VpcId": vpc_id},
                "subnets": subnet_rows,
                "securityGroups": security_rows,
                "endpointPublicAccess": vpc_config.get("endpointPublicAccess", False),
                "endpointPrivateAccess": vpc_config.get("endpointPrivateAccess", False),
                "publicAccessCidrs": vpc_config.get("publicAccessCidrs", []),
                "networkConfig": cluster.get("kubernetesNetworkConfig", {}),
                "discoveredAt": datetime.now(timezone.utc).isoformat(),
            })

    existing = []
    if STORE.exists():
        try:
            existing = json.loads(STORE.read_text()).get("clusters", [])
        except (OSError, json.JSONDecodeError):
            existing = []
    account_id = identity.get("Account", "")
    if requested_region == "all":
        retained = [item for item in existing if item.get("accountId") != account_id]
    else:
        retained = [item for item in existing if not (item.get("accountId") == account_id and item.get("region") == requested_region)]
    clusters = retained + clusters

    STORE.parent.mkdir(parents=True, exist_ok=True)
    temp = STORE.with_suffix(".tmp")
    temp.write_text(json.dumps({"clusters": clusters}, indent=2))
    os.chmod(temp, 0o600)
    temp.replace(STORE)
    return {"clusters": clusters, "identity": identity}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    # Served only through the gateway on the console's own origin, which also
    # enforces sign-in and permissions, so no CORS headers are needed.

    def respond(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self.respond(200, {"ok": True})
        if self.path == "/connections":
            return self.respond(200, connections.list_public(TUNNELS))
        if self.path == "/credentials":
            return self.respond(200, connections.list_credsets())
        if self.path.startswith("/connections/access?"):
            try:
                context = (parse_qs(urlparse(self.path).query).get("context") or [""])[0]
                return self.respond(200, connections.access_info(context))
            except subprocess.TimeoutExpired:
                return self.respond(400, {"error": "AWS did not respond in time"})
            except ValueError as error:
                return self.respond(400, {"error": str(error)})
        if self.path.startswith("/connections/kubeconfig?"):
            try:
                context = (parse_qs(urlparse(self.path).query).get("context") or [""])[0]
                return self.respond(200, connections.kubeconfig_view(context))
            except ValueError as error:
                return self.respond(400, {"error": str(error)})
        url = urlparse(self.path)
        if url.path.startswith("/k8s/"):
            # Cluster views for the console tiles (permission checked by the gateway).
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            context, namespace = query.get("context", ""), query.get("namespace", "")
            views = {
                "/k8s/overview": lambda: k8s.overview(context, namespace),
                "/k8s/events": lambda: k8s.events(context, namespace),
                "/k8s/flow": lambda: k8s.flow(context, namespace, query.get("direction", "all"), query.get("system", "hide") != "show"),
                "/k8s/detail": lambda: k8s.detail(context, namespace, query.get("kind", ""), query.get("name", "")),
                "/k8s/logs": lambda: k8s.logs(context, namespace, query.get("pod", ""), query.get("container", ""),
                                              query.get("previous") == "1", query.get("tail", 300)),
                "/k8s/manifest": lambda: k8s.manifest(context, namespace, query.get("kind", ""), query.get("name", "")),
                "/k8s/nodes": lambda: nodes.nodes(context),
                "/k8s/node": lambda: nodes.node_detail(context, query.get("name", "")),
                "/k8s/dependencies": lambda: awsdeps.verify(context, namespace, query.get("system", "hide") != "show"),
                "/k8s/editable": lambda: edit.editable(context, namespace, query.get("kind", ""), query.get("name", "")),
                "/k8s/version": lambda: edit.version(context, namespace, query.get("kind", ""), query.get("name", ""), query.get("id", "")),
            }
            view = views.get(url.path)
            if not view:
                return self.respond(404, {"error": "Not found"})
            try:
                return self.respond(200, view())
            except ValueError as error:
                return self.respond(400, {"error": str(error), **getattr(error, "details", {})})
            except Exception:
                return self.respond(500, {"error": "Reading the cluster failed unexpectedly"})
        if self.path == "/clusters":
            try:
                return self.respond(200, json.loads(STORE.read_text()) if STORE.exists() else {"clusters": []})
            except (OSError, json.JSONDecodeError):
                return self.respond(500, {"error": "Saved cluster metadata could not be read"})
        self.respond(404, {"error": "Not found"})

    def do_POST(self):
        user = self.headers.get("X-KubeMan-User", "")
        routes = {
            "/discover": discover,
            # Kubeconfig + tunnel per cluster (see kubeman_connections.py).
            "/connections": lambda payload: connections.upsert(payload, TUNNELS),
            "/connections/delete": lambda payload: connections.remove(str(payload.get("context", "")), TUNNELS),
            "/connections/test": lambda payload: connections.test_connection(str(payload.get("context", "")), TUNNELS),
            "/connections/instances": connections.list_instances,
            "/connections/refresh": lambda payload: connections.refresh(str(payload.get("context", "")), TUNNELS),
            "/connections/grant": lambda payload: connections.grant_access(
                str(payload.get("context", "")), str(payload.get("policy", "view")), str(payload.get("credentialId", ""))),
            # Saved AWS credential sets.
            "/credentials": lambda payload: connections.save_credset(payload, TUNNELS),
            "/credentials/check": lambda payload: connections.check_credset(str(payload.get("id", ""))),
            "/credentials/delete": lambda payload: connections.delete_credset(str(payload.get("id", ""))),
            # Changes in the cluster (resources:manage at the gateway).
            "/k8s/action": lambda payload: k8s.act(
                str(payload.get("context", "")), str(payload.get("namespace", "")), str(payload.get("kind", "")),
                str(payload.get("name", "")), str(payload.get("action", "")), user=user,
                replicas=payload.get("replicas"), revision=payload.get("revision")),
            "/k8s/node-action": lambda payload: nodes.node_action(
                str(payload.get("context", "")), str(payload.get("name", "")), str(payload.get("action", "")), user=user),
            "/k8s/review": lambda payload: edit.review(*_object(payload), payload.get("yaml")),
            "/k8s/apply": lambda payload: edit.apply(*_object(payload), payload.get("yaml"), user=user),
            "/k8s/restore": lambda payload: edit.restore(*_object(payload), str(payload.get("version", "")),
                                                         "after" if payload.get("side") == "after" else "before", user=user),
            # Audit archive (settings:manage at the gateway).
            "/audit/s3-test": audit_log.test_s3,
            "/audit/ship-now": lambda payload: audit_log.ship_once(force=True),
        }
        handler = routes.get(self.path)
        if not handler:
            return self.respond(404, {"error": "Not found"})
        # Browsers cannot add this header to cross-site form posts (CSRF guard;
        # the session cookie is SameSite=Lax, which sibling subdomains pass).
        if self.headers.get("X-KubeMan-Request") != "1":
            return self.respond(403, {"error": "Missing request header"})
        payload = None
        try:
            length = int(self.headers.get("Content-Length", "0"))
            limit = 1048576 if self.path in ("/k8s/review", "/k8s/apply") else 65536
            if length <= 0 or length > limit:
                raise ValueError("Invalid request size")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("Invalid request body")
            result = handler(payload)
            _audit(self.path, payload, result, None, user)
            self.respond(200, result)
        except subprocess.TimeoutExpired:
            _audit(self.path, payload, None, "AWS did not respond in time", user)
            self.respond(400, {"error": "AWS did not respond in time"})
        except (ValueError, KeyError, RuntimeError) as error:
            _audit(self.path, payload, None, str(error), user)
            self.respond(400, {"error": str(error), **getattr(error, "details", {})})
        except Exception:
            _audit(self.path, payload, None, "unexpected failure", user)
            self.respond(500, {"error": "The request failed unexpectedly"})


def _object(payload):
    return (str(payload.get("context", "")), str(payload.get("namespace", "")), str(payload.get("kind", "")), str(payload.get("name", "")))


def _audit(path, payload, result, error, user):
    """One audit event per change (reads, tests and dry runs are not logged)."""
    if not isinstance(payload, dict):
        return
    p = payload
    target_object = f"{p.get('namespace', '')}/{p.get('kind', '')}/{p.get('name', '')}"
    event = None
    if path == "/k8s/action":
        detail = {key: p[key] for key in ("replicas", "revision") if p.get(key) not in (None, "")}
        event = (f"k8s.{p.get('action', 'action')}", target_object, str(p.get("context", "")), detail)
    elif path == "/k8s/node-action":
        event = (f"k8s.node.{p.get('action', 'action')}", f"Node/{p.get('name', '')}", str(p.get("context", "")), {})
    elif path in ("/k8s/apply", "/k8s/restore"):
        detail = {"version": (result or {}).get("version"), "added": (result or {}).get("added"), "removed": (result or {}).get("removed"),
                  "diff": ((result or {}).get("diff") or "")[:20000]}
        if path == "/k8s/restore":
            detail["restoredFrom"] = p.get("version")
        event = ("k8s.apply" if path == "/k8s/apply" else "k8s.restore", target_object, str(p.get("context", "")), detail)
    elif path == "/connections":
        tunnel = p.get("tunnel") or {}
        event = ("connection.saved", str(p.get("context") or p.get("clusterName", "")), str(p.get("context") or p.get("clusterName", "")),
                 {"clusterName": p.get("clusterName"), "region": p.get("region"), "tunnel": tunnel.get("mode", "none"),
                  "auth": "credentials" if p.get("credentialId") else "profile" if p.get("profile") else "keys" if p.get("credentials") else "",
                  "roleArn": p.get("roleArn") or None})
    elif path == "/connections/delete":
        event = ("connection.removed", str(p.get("context", "")), str(p.get("context", "")), {})
    elif path == "/connections/refresh":
        event = ("connection.refreshed", str(p.get("context", "")), str(p.get("context", "")), {"changed": (result or {}).get("changed")})
    elif path == "/connections/grant":
        event = ("access.granted", str(p.get("context", "")), str(p.get("context", "")),
                 {"policy": (result or {}).get("policy") or p.get("policy"), "principal": (result or {}).get("principalArn")})
    elif path == "/credentials":
        refreshed = (result or {}).get("refreshed")
        event = ("credentials.renewed" if p.get("id") else "credentials.saved", str(p.get("name") or p.get("id", "")), "",
                 {"identity": ((result or {}).get("credential") or {}).get("identityArn"), "restartedTunnels": refreshed})
    elif path == "/credentials/delete":
        event = ("credentials.removed", str(p.get("id", "")), "", {})
    elif path == "/discover":
        event = ("aws.discovery", str(p.get("region") or "all regions"), "", {"clusters": len((result or {}).get("clusters") or []) if isinstance(result, dict) else None})
    if event:
        action, target, cluster, detail = event
        if error:
            detail = {**detail, "error": error[:500]}
        audit_log.record(user, action, target, {k: v for k, v in detail.items() if v not in (None, "", [])} or None,
                         "failed" if error else "ok", cluster)


def start_tunnels():
    k8s.TUNNELS = TUNNELS
    items = connections.load_connections()
    try:
        connections.write_kubeconfig(items)  # Regenerate in case the format changed.
    except OSError:
        pass
    TUNNELS.sync(items)
    TUNNELS.start_background()


if __name__ == "__main__":
    start_tunnels()
    audit_log.start()
    ThreadingHTTPServer(("0.0.0.0", 7682), Handler).serve_forever()
