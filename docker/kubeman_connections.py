"""Cluster connections: kubeconfig generation for EKS and private-endpoint tunnels.

Used by the kubeman-aws service (docker/aws-discovery-api.py). A connection is
one kubeconfig context: an EKS cluster name + region, the AWS identity used for
IAM authentication (a mounted profile or pasted credentials, optionally with a
role to assume) and an optional tunnel (SSM Session Manager or SSH) for
clusters whose API endpoint is private.

Everything lives in the shell home volume, which kubeman-shell mounts too:

  ~/.kubeman/connections.json       connection records (no secret values)
  ~/.kubeman/managed-kubeconfig     generated kubeconfig, one context per connection
  ~/.kubeman/secrets/aws-credentials  pasted AWS keys, profile "kubeman-<context>" (0600)
  ~/.kubeman/secrets/ssh-<context>.key  SSH private keys (0600)
  ~/.kubeman/secrets/known_hosts    SSH host keys, pinned on first connect

kubectl authenticates with `aws eks get-token` on every token refresh, which is
why pasted keys have to be kept (0600, readable only by the operator user).

Tunnels run in this service's container. The tunnel program (ssh or the
session-manager-plugin) listens on 127.0.0.1:<port + 1000>; a relay exposes it
on <port> to the private compose network, where kubectl in kubeman-shell
reaches it as https://<KUBEMAN_TUNNEL_HOST>:<port> with tls-server-name set to
the EKS endpoint host so the API server certificate still validates.
"""
import configparser
import ipaddress
import json
import os
import re
import shlex
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

STATE_DIR = Path(os.environ.get("KUBEMAN_STATE_DIR") or (Path.home() / ".kubeman"))
CONNECTIONS_FILE = STATE_DIR / "connections.json"
KUBECONFIG_FILE = STATE_DIR / "managed-kubeconfig"
TERMINAL_AWS_CONFIG = STATE_DIR / "aws-config"
TERMINAL_ENV_FILE = STATE_DIR / "terminal-aws.json"
SECRETS_DIR = STATE_DIR / "secrets"
AWS_CREDENTIALS_FILE = SECRETS_DIR / "aws-credentials"
KNOWN_HOSTS_FILE = SECRETS_DIR / "known_hosts"
# The SSM instance last chosen per account/region/VPC ("bastion"), offered first next time.
BASTIONS_FILE = STATE_DIR / "bastions.json"
# Saved AWS credential sets (metadata only; keys live in AWS_CREDENTIALS_FILE).
CREDSETS_FILE = STATE_DIR / "credentials.json"

# Name other containers use to reach the tunnels (the compose service name).
TUNNEL_HOST = os.environ.get("KUBEMAN_TUNNEL_HOST", "kubeman-aws")
TUNNEL_PORT_FIRST = int(os.environ.get("KUBEMAN_TUNNEL_PORT_FIRST", "17001"))
TUNNEL_PORT_LAST = TUNNEL_PORT_FIRST + 199
INTERNAL_PORT_OFFSET = 1000
AWS_BIN = os.environ.get("KUBEMAN_AWS_BIN", "aws")
SSH_BIN = os.environ.get("KUBEMAN_SSH_BIN", "ssh")
KUBECTL_BIN = os.environ.get("KUBEMAN_KUBECTL_BIN", "kubectl")

CONTEXT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
CLUSTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d{1,2}$")
PROFILE_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,64}$")
ROLE_RE = re.compile(r"^arn:aws[a-z-]*:iam::\d{12}:role/[\w+=,.@/-]{1,512}$")
INSTANCE_RE = re.compile(r"^(i|mi)-[0-9a-f]{8,17}$")
HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
SSH_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,31}$")
ACCESS_KEY_RE = re.compile(r"^[A-Z0-9]{16,128}$")
CREDSET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")

_lock = threading.RLock()


class ConnectionError_(ValueError):
    """A request the user can fix; reported back as a 400."""


def now_iso():
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------ credentials ---

_KEY_ALIASES = {
    "aws_access_key_id": "accessKeyId", "accesskeyid": "accessKeyId",
    "aws_secret_access_key": "secretAccessKey", "secretaccesskey": "secretAccessKey",
    "aws_session_token": "sessionToken", "sessiontoken": "sessionToken",
    "aws_security_token": "sessionToken",
    "expiration": "expiration", "aws_credential_expiration": "expiration",
}
_LINE_RE = re.compile(
    r"""^\s*(?:export\s+|set\s+|\$env:)?(?P<key>[A-Za-z_]+)\s*[=:]\s*(?P<q>["']?)(?P<value>[^"'\s,]+)(?P=q)\s*,?\s*$""",
    re.IGNORECASE,
)


def parse_credentials(text):
    """Parse AWS keys pasted in any common form.

    Accepts `export AWS_ACCESS_KEY_ID=...` lines (bash, also `set` / `$Env:`),
    a credentials-file block (`aws_access_key_id = ...`), or the JSON printed by
    `aws sts assume-role` / `get-session-token` / `configure export-credentials`.
    Returns {"accessKeyId", "secretAccessKey", "sessionToken"}.
    """
    text = (text or "").strip()
    if not text:
        raise ConnectionError_("Paste AWS credentials or use a profile")
    found = {}
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as error:
            raise ConnectionError_(f"Credentials JSON is not valid: {error.msg}") from None
        if isinstance(data, dict) and isinstance(data.get("Credentials"), dict):
            data = data["Credentials"]
        if not isinstance(data, dict):
            raise ConnectionError_("Credentials JSON must be an object")
        for key, value in data.items():
            target = _KEY_ALIASES.get(str(key).lower().replace("_", "")) or _KEY_ALIASES.get(str(key).lower())
            if target and isinstance(value, str):
                found[target] = value.strip()
    else:
        for line in text.splitlines():
            match = _LINE_RE.match(line)
            if not match:
                continue
            target = _KEY_ALIASES.get(match.group("key").lower())
            if target:
                found[target] = match.group("value").strip()
    access_key = found.get("accessKeyId", "")
    secret_key = found.get("secretAccessKey", "")
    session_token = found.get("sessionToken", "")
    if not access_key or not secret_key:
        raise ConnectionError_("Could not find an access key ID and secret access key in the pasted credentials")
    if not ACCESS_KEY_RE.match(access_key):
        raise ConnectionError_("The access key ID does not look valid")
    if len(secret_key) < 16:
        raise ConnectionError_("The secret access key does not look valid")
    if access_key.startswith("ASIA") and not session_token:
        raise ConnectionError_("Temporary credentials (ASIA…) also need the session token")
    return {"accessKeyId": access_key, "secretAccessKey": secret_key, "sessionToken": session_token,
            "expiration": found.get("expiration", "")}


def credentials_profile(context):
    return f"kubeman-{context}"


def _read_credentials_file():
    parser = configparser.RawConfigParser()
    if AWS_CREDENTIALS_FILE.exists():
        parser.read(AWS_CREDENTIALS_FILE)
    return parser


def _write_private(path, text):
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SECRETS_DIR, 0o700)
    temp = path.with_name(path.name + ".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    os.chmod(temp, 0o600)
    temp.replace(path)


def store_credentials(context, creds):
    parser = _read_credentials_file()
    section = credentials_profile(context)
    if parser.has_section(section):
        parser.remove_section(section)
    parser.add_section(section)
    parser.set(section, "aws_access_key_id", creds["accessKeyId"])
    parser.set(section, "aws_secret_access_key", creds["secretAccessKey"])
    if creds.get("sessionToken"):
        parser.set(section, "aws_session_token", creds["sessionToken"])
    _write_parser(parser)


def forget_credentials(context):
    parser = _read_credentials_file()
    if parser.remove_section(credentials_profile(context)):
        _write_parser(parser)


def _write_parser(parser):
    from io import StringIO
    buffer = StringIO()
    parser.write(buffer)
    _write_private(AWS_CREDENTIALS_FILE, buffer.getvalue())


def has_stored_credentials(context):
    return _read_credentials_file().has_section(credentials_profile(context))


# ------------------------------------------------------------------- AWS ----

def aws(env, *args, timeout=45):
    command = [AWS_BIN, *args, "--output", "json", "--no-cli-pager"]
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        lines = result.stderr.strip().splitlines()
        raise ConnectionError_(lines[-1] if lines else "AWS request failed")
    return json.loads(result.stdout or "{}")


def base_env():
    env = os.environ.copy()
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN", "AWS_PROFILE"):
        env.pop(name, None)
    return env


def identity_env(record, assume_role=True, session_name="kubeman"):
    """Environment for AWS CLI calls made as this connection's identity."""
    env = base_env()
    env["AWS_REGION"] = env["AWS_DEFAULT_REGION"] = record["region"]
    if record["auth"] == "keys":
        env["AWS_SHARED_CREDENTIALS_FILE"] = str(AWS_CREDENTIALS_FILE)
        env["AWS_PROFILE"] = credentials_profile(record["context"])
    elif record["auth"] == "credentials":
        env["AWS_SHARED_CREDENTIALS_FILE"] = str(AWS_CREDENTIALS_FILE)
        env["AWS_PROFILE"] = credset_profile(record["credentialId"])
    else:
        env["AWS_PROFILE"] = record["profile"]
    if assume_role and record.get("roleArn"):
        assumed = aws(env, "sts", "assume-role", "--role-arn", record["roleArn"], "--role-session-name", session_name)["Credentials"]
        env.pop("AWS_PROFILE", None)
        env["AWS_ACCESS_KEY_ID"] = assumed["AccessKeyId"]
        env["AWS_SECRET_ACCESS_KEY"] = assumed["SecretAccessKey"]
        env["AWS_SESSION_TOKEN"] = assumed["SessionToken"]
    return env


def _temporary_keys_env(region, creds):
    env = base_env()
    env["AWS_REGION"] = env["AWS_DEFAULT_REGION"] = region
    env["AWS_ACCESS_KEY_ID"] = creds["accessKeyId"]
    env["AWS_SECRET_ACCESS_KEY"] = creds["secretAccessKey"]
    if creds.get("sessionToken"):
        env["AWS_SESSION_TOKEN"] = creds["sessionToken"]
    return env


# ------------------------------------------------------- credential sets ---

def credset_profile(credential_id):
    return f"kubeman-cred-{credential_id}"


def load_credsets():
    try:
        data = json.loads(CREDSETS_FILE.read_text())
        return [item for item in data.get("credentials", []) if isinstance(item, dict)]
    except (OSError, json.JSONDecodeError):
        return []


def _save_credsets(items):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    temp = CREDSETS_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps({"credentials": items}, indent=2))
    os.chmod(temp, 0o600)
    temp.replace(CREDSETS_FILE)


def get_credset(credential_id):
    return next((item for item in load_credsets() if item["id"] == credential_id), None)


def _slug(name):
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "credentials"
    return slug if slug[0].isalnum() else f"c{slug}"[:40]


AWS_EXPIRED_MARKERS = ("ExpiredToken", "expired", "RequestExpired")
AWS_INVALID_MARKERS = ("InvalidClientTokenId", "UnrecognizedClient", "security token included in the request is invalid",
                       "SignatureDoesNotMatch", "AuthFailure", "InvalidAccessKeyId")


def classify_aws_error(message):
    """'expired' / 'invalid' / '' for an AWS CLI error line."""
    if any(marker in message for marker in AWS_EXPIRED_MARKERS):
        return "expired"
    if any(marker in message for marker in AWS_INVALID_MARKERS):
        return "invalid"
    return ""


def _credset_env(credential_id, region="us-east-1"):
    env = base_env()
    env["AWS_REGION"] = env["AWS_DEFAULT_REGION"] = region
    env["AWS_SHARED_CREDENTIALS_FILE"] = str(AWS_CREDENTIALS_FILE)
    env["AWS_PROFILE"] = credset_profile(credential_id)
    return env


def _mark_credset(credential_id, **fields):
    items = load_credsets()
    for item in items:
        if item["id"] == credential_id:
            item.update(fields)
    _save_credsets(items)


def credset_usage(credential_id):
    return [item["context"] for item in load_connections() if item.get("auth") == "credentials" and item.get("credentialId") == credential_id]


def public_credset(item):
    expires = item.get("expiresAt", "")
    status = item.get("status", "unknown")
    if status == "ok" and expires:
        try:
            if datetime.fromisoformat(expires.replace("Z", "+00:00")) <= datetime.now(timezone.utc):
                status = "expired"
        except ValueError:
            pass
    return {**item, "status": status, "usedBy": credset_usage(item["id"])}


def list_credsets():
    return {"credentials": [public_credset(item) for item in load_credsets()]}


def save_credset(payload, tunnels=None):
    """Create or replace a named set of AWS keys. Replacing keys (e.g. fresh
    temporary credentials) updates every connection and tunnel using the set."""
    with _lock:
        credential_id = _clean(payload, "id", 64)
        name = _clean(payload, "name", 80)
        creds = parse_credentials(_clean(payload, "credentials", 8192))
        items = load_credsets()
        existing = next((item for item in items if item["id"] == credential_id), None) if credential_id else None
        if credential_id and not existing:
            raise ConnectionError_("Those saved credentials no longer exist")
        if not existing:
            if not name:
                raise ConnectionError_("Give these credentials a name, e.g. the account or role")
            credential_id = base = _slug(name)
            counter = 2
            while any(item["id"] == credential_id for item in items):
                credential_id = f"{base[:37]}-{counter}"
                counter += 1
        identity = aws(_temporary_keys_env("us-east-1", creds), "sts", "get-caller-identity")
        expires_at, estimated = _expiry(creds, payload.get("validForMinutes"))
        store_credset_keys(credential_id, creds)
        record = {
            "id": credential_id, "name": name or existing["name"],
            "accessKeyTail": creds["accessKeyId"][-4:], "temporary": bool(creds["sessionToken"]),
            "expiresAt": expires_at, "expiresEstimated": estimated, "accountId": identity.get("Account", ""),
            "identityArn": identity.get("Arn", ""), "updatedAt": now_iso(), "checkedAt": now_iso(),
            "status": "ok", "message": "",
        }
        items = [item for item in items if item["id"] != credential_id] + [record]
        items.sort(key=lambda item: item["name"].lower())
        _save_credsets(items)
        users = credset_usage(credential_id)
        if tunnels and users:
            tunnels.restart(users, load_connections())
        return {"credential": public_credset(record), "refreshed": users}


def _expiry(creds, valid_for_minutes):
    """(ISO expiry, estimated?). Exact when the pasted text had an Expiration
    (STS / export-credentials JSON); otherwise from the chosen 'valid for'."""
    exact = creds.get("expiration", "")
    if exact:
        try:
            moment = datetime.fromisoformat(exact.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            return moment.astimezone(timezone.utc).isoformat(), False
        except ValueError:
            pass
    try:
        minutes = int(valid_for_minutes or 0)
    except (TypeError, ValueError):
        minutes = 0
    if creds.get("sessionToken") and 0 < minutes <= 7 * 24 * 60:
        from datetime import timedelta
        return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(), True
    return "", False


def store_credset_keys(credential_id, creds):
    parser = _read_credentials_file()
    section = credset_profile(credential_id)
    if parser.has_section(section):
        parser.remove_section(section)
    parser.add_section(section)
    parser.set(section, "aws_access_key_id", creds["accessKeyId"])
    parser.set(section, "aws_secret_access_key", creds["secretAccessKey"])
    if creds.get("sessionToken"):
        parser.set(section, "aws_session_token", creds["sessionToken"])
    _write_parser(parser)


def check_credset(credential_id):
    """Ask STS who these keys are; records ok / expired / invalid."""
    if not get_credset(credential_id):
        raise ConnectionError_("Those saved credentials no longer exist")
    try:
        identity = aws(_credset_env(credential_id), "sts", "get-caller-identity", timeout=20)
        _mark_credset(credential_id, status="ok", message="", checkedAt=now_iso(), identityArn=identity.get("Arn", ""))
    except (ConnectionError_, subprocess.TimeoutExpired) as error:
        message = str(error) or "AWS did not respond"
        _mark_credset(credential_id, status=classify_aws_error(message) or "error", message=message, checkedAt=now_iso())
    return {"credential": public_credset(get_credset(credential_id))}


def delete_credset(credential_id):
    with _lock:
        if not get_credset(credential_id):
            raise ConnectionError_("Those saved credentials no longer exist")
        users = credset_usage(credential_id)
        if users:
            raise ConnectionError_(f"Still used by {', '.join(users)}. Switch those connections to other credentials first.")
        _save_credsets([item for item in load_credsets() if item["id"] != credential_id])
        parser = _read_credentials_file()
        if parser.remove_section(credset_profile(credential_id)):
            _write_parser(parser)
        return {"ok": True}


def diagnose_identity(context):
    """Why a connection's AWS identity might be failing: (code, message, credential).
    code is 'credentials_expired', 'credentials_invalid' or '' (identity works)."""
    record = next((item for item in load_connections() if item["context"] == context), None)
    if not record:
        return "", "", None
    credset = get_credset(record.get("credentialId", "")) if record.get("auth") == "credentials" else None
    try:
        aws(identity_env(record, assume_role=bool(record.get("roleArn")), session_name="kubeman-check"), "sts", "get-caller-identity", timeout=20)
    except (ConnectionError_, subprocess.TimeoutExpired) as error:
        message = str(error) or "AWS did not respond"
        kind = classify_aws_error(message)
        if credset:
            _mark_credset(credset["id"], status=kind or "error", message=message, checkedAt=now_iso())
        if kind:
            return f"credentials_{kind}", message, credset
        return "aws_error", message, credset
    if credset and credset.get("status") != "ok":
        _mark_credset(credset["id"], status="ok", message="", checkedAt=now_iso())
    return "", "", credset


# ------------------------------------------------------------ connections ---

def load_connections():
    try:
        data = json.loads(CONNECTIONS_FILE.read_text())
        return [item for item in data.get("connections", []) if isinstance(item, dict)]
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError):
        return []


def save_connections(items):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    temp = CONNECTIONS_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps({"connections": items}, indent=2))
    os.chmod(temp, 0o600)
    temp.replace(CONNECTIONS_FILE)


def ssh_key_path(context):
    return SECRETS_DIR / f"ssh-{context}.key"


def _clean(payload, key, limit=256):
    value = payload.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ConnectionError_(f"{key} must be text")
    value = value.strip()
    if len(value) > limit:
        raise ConnectionError_(f"{key} is too long")
    return value


def _valid_host(value):
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return bool(HOSTNAME_RE.match(value))


def _free_port(items, context):
    for item in items:
        if item["context"] == context and item.get("tunnel", {}).get("port"):
            return item["tunnel"]["port"]
    used = {item.get("tunnel", {}).get("port") for item in items}
    for port in range(TUNNEL_PORT_FIRST, TUNNEL_PORT_LAST + 1):
        if port not in used:
            return port
    raise ConnectionError_("No free tunnel ports left")


def validate_request(payload, existing):
    """Normalize a create/update request. Returns (record, creds, ssh_key)."""
    cluster = _clean(payload, "clusterName", 100)
    region = _clean(payload, "region", 32)
    context = _clean(payload, "context", 100) or cluster
    profile = _clean(payload, "profile", 64)
    role_arn = _clean(payload, "roleArn", 600)
    credentials_text = _clean(payload, "credentials", 8192)
    credential_id = _clean(payload, "credentialId", 64)
    if not CLUSTER_RE.match(cluster):
        raise ConnectionError_("Enter the EKS cluster name")
    if not REGION_RE.match(region):
        raise ConnectionError_("Enter a single AWS region, e.g. eu-central-1")
    if not CONTEXT_RE.match(context):
        raise ConnectionError_("Context name may contain letters, digits, dot, dash and underscore")
    if role_arn and not ROLE_RE.match(role_arn):
        raise ConnectionError_("Role ARN must look like arn:aws:iam::123456789012:role/Name")
    previous = next((item for item in existing if item["context"] == context), None)

    creds = None
    if credential_id:
        if not get_credset(credential_id):
            raise ConnectionError_("Those saved credentials no longer exist")
        auth = "credentials"
    elif credentials_text:
        creds = parse_credentials(credentials_text)
        auth = "keys"
    elif profile:
        if not PROFILE_RE.match(profile):
            raise ConnectionError_("Profile name is not valid")
        auth = "profile"
    elif previous and previous["auth"] == "keys" and has_stored_credentials(context):
        auth = "keys"  # Editing a connection without re-pasting its keys.
    else:
        raise ConnectionError_("Choose an AWS profile or paste credentials")

    tunnel_in = payload.get("tunnel") or {}
    if not isinstance(tunnel_in, dict):
        raise ConnectionError_("Invalid tunnel settings")
    mode = _clean(tunnel_in, "mode", 8) or "none"
    tunnel = {"mode": mode}
    ssh_key = None
    if mode == "ssm":
        target = _clean(tunnel_in, "target", 32)
        if not INSTANCE_RE.match(target):
            raise ConnectionError_("SSM target must be an instance ID such as i-0123456789abcdef0")
        tunnel["target"] = target
        target_name = _clean(tunnel_in, "targetName", 256)
        if target_name:
            tunnel["targetName"] = target_name
    elif mode == "ssh":
        host = _clean(tunnel_in, "host", 253)
        user = _clean(tunnel_in, "user", 32) or "ec2-user"
        port_text = str(tunnel_in.get("sshPort") or "22").strip()
        if not _valid_host(host):
            raise ConnectionError_("SSH host must be a hostname or IP address")
        if not SSH_USER_RE.match(user):
            raise ConnectionError_("SSH user is not valid")
        if not port_text.isdigit() or not 0 < int(port_text) < 65536:
            raise ConnectionError_("SSH port must be between 1 and 65535")
        key_text = tunnel_in.get("privateKey") or ""
        if not isinstance(key_text, str) or len(key_text) > 16384:
            raise ConnectionError_("SSH private key is too long")
        key_text = key_text.strip()
        if key_text:
            if "PRIVATE KEY-----" not in key_text:
                raise ConnectionError_("Paste an unencrypted private key (-----BEGIN … PRIVATE KEY-----)")
            if "ENCRYPTED" in key_text or "Proc-Type: 4,ENCRYPTED" in key_text:
                raise ConnectionError_("Passphrase-protected keys are not supported; paste an unencrypted key")
            ssh_key = key_text + "\n"
        elif not ssh_key_path(context).exists():
            raise ConnectionError_("Paste the SSH private key for the bastion")
        tunnel.update({"host": host, "user": user, "sshPort": int(port_text)})
    elif mode != "none":
        raise ConnectionError_("Tunnel mode must be none, ssm or ssh")
    if mode != "none":
        tunnel["port"] = _free_port(existing, context)

    record = {
        "context": context, "clusterName": cluster, "region": region,
        "auth": auth, "profile": profile if auth == "profile" else "",
        "credentialId": credential_id if auth == "credentials" else "",
        "roleArn": role_arn, "tunnel": tunnel,
    }
    return record, creds, ssh_key


def describe(record, env):
    identity = aws(env, "sts", "get-caller-identity")
    cluster = aws(env, "eks", "describe-cluster", "--name", record["clusterName"]).get("cluster", {})
    endpoint = cluster.get("endpoint", "")
    ca = (cluster.get("certificateAuthority") or {}).get("data", "")
    if not endpoint or not ca:
        raise ConnectionError_(f"Cluster {record['clusterName']} has no API endpoint yet (status {cluster.get('status', 'unknown')})")
    vpc = cluster.get("resourcesVpcConfig", {})
    return {
        "endpoint": endpoint, "certificateAuthority": ca, "vpcId": vpc.get("vpcId", ""),
        "status": cluster.get("status", ""), "version": cluster.get("version", ""),
        "arn": cluster.get("arn", ""),
        "endpointPublicAccess": bool(vpc.get("endpointPublicAccess")),
        "endpointPrivateAccess": bool(vpc.get("endpointPrivateAccess")),
        "identityArn": identity.get("Arn", ""), "accountId": identity.get("Account", ""),
        "authenticationMode": (cluster.get("accessConfig") or {}).get("authenticationMode", "CONFIG_MAP"),
    }


def request_env(record, creds, session_name):
    """AWS environment for a request that may not be saved yet: pasted keys are
    used directly (and only stored once the connection is saved)."""
    if not creds:
        return identity_env(record, session_name=session_name)
    env = _temporary_keys_env(record["region"], creds)
    if record["roleArn"]:
        assumed = aws(env, "sts", "assume-role", "--role-arn", record["roleArn"], "--role-session-name", session_name)["Credentials"]
        env = _temporary_keys_env(record["region"], {"accessKeyId": assumed["AccessKeyId"], "secretAccessKey": assumed["SecretAccessKey"], "sessionToken": assumed["SessionToken"]})
    return env


# ---------------------------------------------------------- SSM bastions ---

def bastion_key(account_id, region, vpc_id):
    return f"{account_id}/{region}/{vpc_id or '-'}"


def load_bastions():
    try:
        data = json.loads(BASTIONS_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def pin_bastion(record):
    """Remember the SSM instance used for this account/region/VPC."""
    tunnel = record["tunnel"]
    bastions = load_bastions()
    bastions[bastion_key(record.get("accountId", ""), record["region"], record.get("vpcId", ""))] = {
        "instanceId": tunnel["target"], "name": tunnel.get("targetName", ""), "pinnedAt": now_iso(),
        "context": record["context"],
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    temp = BASTIONS_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(bastions, indent=2))
    temp.replace(BASTIONS_FILE)


def _tag(tags, key):
    return next((tag.get("Value", "") for tag in tags or [] if tag.get("Key") == key), "")


def list_instances(payload):
    """Running EC2 instances an SSM tunnel could go through, best candidates first:
    the pinned bastion, then instances in the cluster's VPC, then SSM-online ones."""
    existing = load_connections()
    record, creds, _ = validate_request({**payload, "tunnel": {"mode": "none"}}, existing)
    env = request_env(record, creds, "kubeman-instances")
    account_id = aws(env, "sts", "get-caller-identity").get("Account", "")
    vpc_id, cluster_error = "", ""
    try:
        cluster = aws(env, "eks", "describe-cluster", "--name", record["clusterName"]).get("cluster", {})
        vpc_id = cluster.get("resourcesVpcConfig", {}).get("vpcId", "")
    except ConnectionError_ as error:
        cluster_error = str(error)
    reservations = aws(env, "ec2", "describe-instances", "--filters", "Name=instance-state-name,Values=running", timeout=90).get("Reservations", [])
    try:
        info = aws(env, "ssm", "describe-instance-information", timeout=60).get("InstanceInformationList", [])
        ssm = {item.get("InstanceId"): item.get("PingStatus", "") for item in info}
    except ConnectionError_:
        ssm = None  # No ssm:DescribeInstanceInformation; the list still works.
    pinned = load_bastions().get(bastion_key(account_id, record["region"], vpc_id), {})
    instances = []
    for reservation in reservations:
        for item in reservation.get("Instances", []):
            instance_id = item.get("InstanceId", "")
            instances.append({
                "instanceId": instance_id,
                "name": _tag(item.get("Tags"), "Name"),
                "privateIp": item.get("PrivateIpAddress", ""),
                "availabilityZone": (item.get("Placement") or {}).get("AvailabilityZone", ""),
                "instanceType": item.get("InstanceType", ""),
                "vpcId": item.get("VpcId", ""),
                "platform": item.get("PlatformDetails", ""),
                "inClusterVpc": bool(vpc_id) and item.get("VpcId") == vpc_id,
                "ssm": "unknown" if ssm is None else ("online" if ssm.get(instance_id) == "Online" else "offline" if instance_id in ssm else "none"),
                "pinned": instance_id == pinned.get("instanceId"),
            })
    rank = {"online": 0, "unknown": 1, "offline": 2, "none": 3}
    instances.sort(key=lambda item: (not item["pinned"], not item["inClusterVpc"], rank[item["ssm"]], (item["name"] or "~").lower(), item["instanceId"]))
    return {"instances": instances, "vpcId": vpc_id, "pinned": pinned.get("instanceId", ""),
            "ssmStatusKnown": ssm is not None, "clusterError": cluster_error}


def upsert(payload, tunnels=None):
    with _lock:
        existing = load_connections()
        record, creds, ssh_key = validate_request(payload, existing)
        # Validate the identity and fetch the cluster before saving anything.
        env = request_env(record, creds, "kubeman-connect")
        details = describe(record, env)
        record.update(details)
        record["updatedAt"] = now_iso()

        if creds:
            store_credentials(record["context"], creds)
        elif record["auth"] in ("profile", "credentials"):
            forget_credentials(record["context"])
        if ssh_key:
            _write_private(ssh_key_path(record["context"]), ssh_key)
        if record["tunnel"]["mode"] != "ssh" and ssh_key_path(record["context"]).exists():
            ssh_key_path(record["context"]).unlink()

        items = [item for item in existing if item["context"] != record["context"]] + [record]
        items.sort(key=lambda item: item["context"])
        save_connections(items)
        write_kubeconfig(items)
        if tunnels:
            tunnels.sync(items)
        if record["tunnel"]["mode"] == "ssm":
            pin_bastion(record)

        warnings = []
        if record["tunnel"]["mode"] == "none" and not record["endpointPublicAccess"]:
            warnings.append("This cluster's API endpoint is private. Add an SSM or SSH tunnel unless KubeMan runs inside its VPC.")
        return {"connection": public_record(record, tunnels), "warnings": warnings}


def remove(context, tunnels=None):
    with _lock:
        items = load_connections()
        if not any(item["context"] == context for item in items):
            raise ConnectionError_("No such connection")
        items = [item for item in items if item["context"] != context]
        save_connections(items)
        write_kubeconfig(items)
        forget_credentials(context)
        if ssh_key_path(context).exists():
            ssh_key_path(context).unlink()
        if tunnels:
            tunnels.sync(items)
        return {"ok": True}


def public_record(record, tunnels=None):
    item = {key: value for key, value in record.items() if key != "certificateAuthority"}
    item["hasStoredCredentials"] = record["auth"] == "keys"
    if record["auth"] == "credentials":
        credset = get_credset(record.get("credentialId", "")) or {}
        item["credentialName"] = credset.get("name", "(deleted)")
        item["credentialStatus"] = credset.get("status", "unknown")
    if record.get("tunnel", {}).get("mode", "none") != "none":
        item["tunnelStatus"] = tunnels.status(record["context"]) if tunnels else {"state": "unknown"}
    return item


def list_public(tunnels=None):
    return {"connections": [public_record(item, tunnels) for item in load_connections()]}


# ------------------------------------------------------------- kubeconfig ---

def kubeconfig_entry(record):
    """kubeconfig cluster/user/context for one connection (as dicts)."""
    name = f"kubeman/{record['context']}"
    host = urlparse(record["endpoint"]).hostname or ""
    cluster = {"certificate-authority-data": record["certificateAuthority"]}
    tunnel = record.get("tunnel", {})
    if tunnel.get("mode", "none") != "none":
        cluster["server"] = f"https://{TUNNEL_HOST}:{tunnel['port']}"
        cluster["tls-server-name"] = host
    else:
        cluster["server"] = record["endpoint"]

    if record["auth"] in ("keys", "credentials"):
        profile = credentials_profile(record["context"]) if record["auth"] == "keys" else credset_profile(record["credentialId"])
        env = [{"name": "AWS_SHARED_CREDENTIALS_FILE", "value": str(AWS_CREDENTIALS_FILE)}]
    else:
        profile = record["profile"]
        env = []
    args = ["--profile", profile, "--region", record["region"], "eks", "get-token",
            "--cluster-name", record["clusterName"], "--output", "json"]
    if record.get("roleArn"):
        args += ["--role-arn", record["roleArn"]]
    user = {"exec": {
        "apiVersion": "client.authentication.k8s.io/v1beta1",
        "command": AWS_BIN, "args": args, "env": env or None,
        "interactiveMode": "Never", "provideClusterInfo": False,
    }}
    if user["exec"]["env"] is None:
        del user["exec"]["env"]
    return (
        {"name": name, "cluster": cluster},
        {"name": name, "user": user},
        {"name": record["context"], "context": {"cluster": name, "user": name}},
    )


def build_kubeconfig(items):
    config = {"apiVersion": "v1", "kind": "Config", "preferences": {}, "clusters": [], "users": [], "contexts": []}
    for record in items:
        cluster, user, context = kubeconfig_entry(record)
        config["clusters"].append(cluster)
        config["users"].append(user)
        config["contexts"].append(context)
    return config


def _yaml(value, indent=0):
    """Small YAML writer for kubeconfig-shaped data (dicts, lists, scalars)."""
    pad = "  " * indent
    if isinstance(value, dict):
        lines = []
        for key, item in value.items():
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{pad}{key}:")
                lines.append(_yaml(item, indent + 1))
            else:
                lines.append(f"{pad}{key}: {_scalar(item)}")
        return "\n".join(lines)
    if isinstance(value, list):
        lines = []
        for item in value:
            if isinstance(item, dict) and item:
                body = _yaml(item, indent + 1).split("\n")
                lines.append(f"{pad}- {body[0].lstrip()}")
                lines.extend(body[1:])
            else:
                lines.append(f"{pad}- {_scalar(item)}")
        return "\n".join(lines)
    return f"{pad}{_scalar(value)}"


def _scalar(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None or value == {} or value == []:
        return "null" if value is None else ("{}" if value == {} else "[]")
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    needs_quotes = (
        text == "" or text != text.strip() or ": " in text or " #" in text or text.endswith(":")
        or text[0] in "[]{},#&*!|>'\"%@`" or re.match(r"^[-?:](\s|$)", text)
        or text.lower() in ("true", "false", "null", "yes", "no", "on", "off", "~")
        or re.match(r"^[-+.\d][\d._eE+-]*$", text)
    )
    return json.dumps(text) if needs_quotes else text


def kubeconfig_view(context):
    """The kubeconfig KubeMan generated for one connection, as kubectl sees it
    (CA shortened for display), with how it reaches the API server."""
    record = next((item for item in load_connections() if item["context"] == context), None)
    if not record:
        raise ConnectionError_("No such connection")
    cluster, user, ctx = kubeconfig_entry(record)
    ca = cluster["cluster"]["certificate-authority-data"]
    shown = {**cluster, "cluster": {**cluster["cluster"], "certificate-authority-data": f"{ca[:24]}…({len(ca)} chars)"}}
    config = {"apiVersion": "v1", "kind": "Config", "current-context": context,
              "clusters": [shown], "users": [user], "contexts": [ctx]}
    tunnel = record.get("tunnel", {})
    return {
        "context": context, "yaml": _yaml(config) + "\n", "server": cluster["cluster"]["server"],
        "tlsServerName": cluster["cluster"].get("tls-server-name", ""), "endpoint": record["endpoint"],
        "tunnel": {"mode": tunnel.get("mode", "none"), "port": tunnel.get("port")},
        "updatedAt": record.get("updatedAt", ""), "file": str(KUBECONFIG_FILE),
    }


def refresh(context, tunnels=None):
    """Read the cluster from AWS again (endpoint, CA, version, access) and
    rewrite its kubeconfig. Only needed if the cluster itself changed."""
    with _lock:
        items = load_connections()
        record = next((item for item in items if item["context"] == context), None)
        if not record:
            raise ConnectionError_("No such connection")
        details = describe(record, identity_env(record, session_name="kubeman-refresh"))
        changed = [key for key in ("endpoint", "certificateAuthority", "version", "endpointPublicAccess", "endpointPrivateAccess", "vpcId")
                   if record.get(key) != details.get(key)]
        record.update(details)
        record["refreshedAt"] = now_iso()
        save_connections(items)
        write_kubeconfig(items)
        if tunnels and "endpoint" in changed:
            tunnels.sync(items)
        return {"connection": public_record(record, tunnels), "changed": changed}


# ------------------------------------------------- access inside the cluster ---

EKS_ACCESS_POLICIES = {
    "view": ("AmazonEKSViewPolicy", "Read most objects (not Secrets), cluster-wide"),
    "edit": ("AmazonEKSEditPolicy", "Read and change most objects in namespaces"),
    "admin": ("AmazonEKSAdminPolicy", "Namespace admin, incl. RBAC inside namespaces"),
    "cluster-admin": ("AmazonEKSClusterAdminPolicy", "Full cluster admin (system:masters equivalent)"),
}


def policy_arn(key, partition="aws"):
    return f"arn:{partition}:eks::aws:cluster-access-policy/{EKS_ACCESS_POLICIES[key][0]}"


def principal_arns(caller_arn, env=None):
    """(access-entry ARN, aws-auth ARN) for the identity STS reports. A session
    of an assumed role (SSO included) is granted through its role: access
    entries want the role's full ARN (with its path), aws-auth wants it without."""
    match = re.match(r"^arn:(aws[\w-]*):sts::(\d+):assumed-role/([^/]+)/", caller_arn or "")
    if not match:
        return caller_arn, re.sub(r":(user|role)/.*/([^/]+)$", r":\1/\2", caller_arn or "")
    partition, account, name = match.groups()
    plain = f"arn:{partition}:iam::{account}:role/{name}"
    full = plain
    if env is not None:
        try:
            full = aws(env, "iam", "get-role", "--role-name", name, timeout=20).get("Role", {}).get("Arn") or plain
        except Exception:
            # Without iam:GetRole the path is unknown; SSO roles always live under this one.
            if name.startswith("AWSReservedSSO_"):
                full = f"arn:{partition}:iam::{account}:role/aws-reserved/sso.amazonaws.com/{name}"
    return full, plain


def _connection(context):
    record = next((item for item in load_connections() if item["context"] == context), None)
    if not record:
        raise ConnectionError_("No such connection")
    return record


def access_info(context):
    """Who this connection signs in as, how the cluster maps IAM identities
    (access entries and/or aws-auth), what is granted now, and the commands
    that grant access."""
    record = _connection(context)
    env = identity_env(record, session_name="kubeman-access")
    caller = aws(env, "sts", "get-caller-identity").get("Arn", "")
    entry_arn, map_arn = principal_arns(caller, env)
    mode, notes = record.get("authenticationMode") or "", []
    try:
        cluster = aws(env, "eks", "describe-cluster", "--name", record["clusterName"]).get("cluster", {})
        mode = (cluster.get("accessConfig") or {}).get("authenticationMode", "CONFIG_MAP")
    except ConnectionError_ as error:
        notes.append(f"Could not read the cluster's authentication mode: {error}")
    has_entry, policies = None, []
    if mode != "CONFIG_MAP":
        try:
            entries = aws(env, "eks", "list-access-entries", "--cluster-name", record["clusterName"]).get("accessEntries", [])
            has_entry = entry_arn in entries
            if has_entry:
                listed = aws(env, "eks", "list-associated-access-policies", "--cluster-name", record["clusterName"],
                             "--principal-arn", entry_arn).get("associatedAccessPolicies", [])
                policies = [{"policy": item.get("policyArn", "").rsplit("/", 1)[-1],
                             "scope": (item.get("accessScope") or {}).get("type", ""),
                             "namespaces": (item.get("accessScope") or {}).get("namespaces", [])} for item in listed]
        except ConnectionError_ as error:
            notes.append(f"This identity cannot list access entries ({error}); that is fine if someone else grants access.")
    partition = entry_arn.split(":")[1] if entry_arn.startswith("arn:") else "aws"
    base = ["aws", "eks", "--region", record["region"]]
    cluster_arg = ["--cluster-name", record["clusterName"]]
    commands = []
    if mode == "CONFIG_MAP":
        commands.append(" ".join(shlex.quote(part) for part in [*base, "update-cluster-config", "--name", record["clusterName"],
                                                                 "--access-config", "authenticationMode=API_AND_CONFIG_MAP"]))
    commands.append(" ".join(shlex.quote(part) for part in [*base, "create-access-entry", *cluster_arg, "--principal-arn", entry_arn]))
    commands.append(" ".join(shlex.quote(part) for part in [*base, "associate-access-policy", *cluster_arg, "--principal-arn", entry_arn,
                                                             "--policy-arn", policy_arn("view", partition), "--access-scope", "type=cluster"]))
    kind = "mapUsers" if ":user/" in map_arn else "mapRoles"
    key = "userarn" if kind == "mapUsers" else "rolearn"
    aws_auth = (f"# kubectl edit configmap aws-auth -n kube-system  → under data.{kind}:\n"
                f"- {key}: {map_arn}\n  username: kubeman\n  groups:\n    - kubeman-viewers\n"
                f"# then bind the group, e.g.:\n"
                f"kubectl create clusterrolebinding kubeman-viewers --clusterrole=view --group=kubeman-viewers")
    return {
        "context": context, "clusterName": record["clusterName"], "region": record["region"],
        "callerArn": caller, "principalArn": entry_arn, "awsAuthArn": map_arn,
        "authenticationMode": mode, "accessEntry": has_entry, "policies": policies, "notes": notes,
        "commands": commands, "awsAuth": aws_auth,
        "policyOptions": [{"key": key, "name": name, "description": text} for key, (name, text) in EKS_ACCESS_POLICIES.items()],
    }


def grant_access(context, policy="view", credential_id=""):
    """Give this connection's identity an EKS access entry and an access policy.
    The AWS calls are made as the chosen saved credentials, or as the
    connection itself; either needs eks:CreateAccessEntry and
    eks:AssociateAccessPolicy (IAM permissions, not Kubernetes ones)."""
    if policy not in EKS_ACCESS_POLICIES:
        raise ConnectionError_("Pick one of: " + ", ".join(EKS_ACCESS_POLICIES))
    record = _connection(context)
    info = access_info(context)
    if info["authenticationMode"] == "CONFIG_MAP":
        raise ConnectionError_("This cluster only reads aws-auth (authentication mode CONFIG_MAP), so access entries "
                               "have no effect. Switch it to API_AND_CONFIG_MAP (one-way; aws-auth keeps working) "
                               "or add the aws-auth mapping shown below.")
    if credential_id:
        if not get_credset(credential_id):
            raise ConnectionError_("Those saved credentials no longer exist")
        env = _credset_env(credential_id, record["region"])
    else:
        env = identity_env(record, session_name="kubeman-grant")
    principal = info["principalArn"]
    partition = principal.split(":")[1] if principal.startswith("arn:") else "aws"
    created = True
    try:
        aws(env, "eks", "create-access-entry", "--cluster-name", record["clusterName"], "--principal-arn", principal)
    except ConnectionError_ as error:
        if "ResourceInUse" not in str(error) and "already in use" not in str(error):
            raise ConnectionError_(f"Creating the access entry failed: {error}")
        created = False
    try:
        aws(env, "eks", "associate-access-policy", "--cluster-name", record["clusterName"], "--principal-arn", principal,
            "--policy-arn", policy_arn(policy, partition), "--access-scope", "type=cluster")
    except ConnectionError_ as error:
        raise ConnectionError_(f"Associating {EKS_ACCESS_POLICIES[policy][0]} failed: {error}")
    return {"principalArn": principal, "policy": EKS_ACCESS_POLICIES[policy][0], "createdEntry": created}


def _write_state_file(path, text):
    temp = path.with_name(path.name + ".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    temp.replace(path)


def terminal_profile(context):
    return "kubeman-role-" + re.sub(r"[^A-Za-z0-9_.-]", "-", context)


def write_terminal_aws(items):
    """Let `aws` in the terminal act as each connection: an AWS config file
    (the mounted ~/.aws/config plus a role profile per connection that assumes
    a role) and, per context, the variables the terminal exports."""
    mounted = Path.home() / ".aws" / "config"
    try:
        base_config = mounted.read_text()
    except OSError:
        base_config = ""
    sections, contexts = [], {}
    for record in items:
        if record["auth"] == "keys":
            source = credentials_profile(record["context"])
        elif record["auth"] == "credentials":
            source = credset_profile(record.get("credentialId", ""))
        else:
            source = record.get("profile") or "default"
        profile = source
        if record.get("roleArn"):
            profile = terminal_profile(record["context"])
            sections.append(f"[profile {profile}]\nrole_arn = {record['roleArn']}\nsource_profile = {source}\n"
                            f"role_session_name = kubeman-terminal\nregion = {record['region']}\n")
        contexts[record["context"]] = {
            "AWS_PROFILE": profile, "AWS_REGION": record["region"], "AWS_DEFAULT_REGION": record["region"],
            "AWS_CONFIG_FILE": str(TERMINAL_AWS_CONFIG), "AWS_SHARED_CREDENTIALS_FILE": str(AWS_CREDENTIALS_FILE)
            if record["auth"] in ("keys", "credentials") else str(Path.home() / ".aws" / "credentials"),
            "clusterName": record["clusterName"], "roleArn": record.get("roleArn", ""),
        }
    header = "# Generated by KubeMan: the mounted ~/.aws/config, then one profile per connection that assumes a role.\n"
    _write_state_file(TERMINAL_AWS_CONFIG, header + base_config.rstrip() + ("\n\n" if base_config.strip() else "") + "\n".join(sections))
    _write_state_file(TERMINAL_ENV_FILE, json.dumps(contexts, indent=2))


def write_kubeconfig(items):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    # JSON is valid YAML, and kubectl reads both.
    _write_state_file(KUBECONFIG_FILE, json.dumps(build_kubeconfig(items), indent=2))
    try:
        write_terminal_aws(items)
    except OSError:
        pass


def _kubectl_test(context, args, timeout):
    command = [KUBECTL_BIN, "--kubeconfig", str(KUBECONFIG_FILE), "--context", context, "--request-timeout", f"{timeout}s", *args]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout + 10, env=base_env())
    except subprocess.TimeoutExpired:
        return 1, "", "Timed out waiting for the Kubernetes API"
    return result.returncode, result.stdout, result.stderr


def _last_line(text, fallback):
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    return lines[-1] if lines else fallback


def check_tls(record, timeout=8):
    """TLS handshake with the API server the way kubectl reaches it: through the
    tunnel's port (verifying the EKS certificate for the endpoint name) or directly."""
    import base64
    import ssl
    endpoint = urlparse(record["endpoint"])
    host, port = endpoint.hostname, endpoint.port or 443
    tunnel = record.get("tunnel", {})
    via_tunnel = tunnel.get("mode", "none") != "none"
    target = ("127.0.0.1", tunnel["port"]) if via_tunnel else (host, port)
    try:
        context = ssl.create_default_context(cadata=base64.b64decode(record["certificateAuthority"]).decode())
    except (ValueError, ssl.SSLError):
        return False, "The stored cluster CA certificate could not be read; edit and save the connection again"
    try:
        with socket.create_connection(target, timeout=timeout) as sock:
            with context.wrap_socket(sock, server_hostname=host) as tls:
                return True, f"TLS to {host} verified ({tls.version()}){' through the tunnel' if via_tunnel else ''}"
    except ssl.SSLCertVerificationError as error:
        return False, f"The server's certificate does not match this cluster: {error.verify_message}"
    except ConnectionRefusedError:
        return False, "Nothing is listening on the tunnel port" if via_tunnel else f"{host}:{port} refused the connection"
    except (socket.timeout, TimeoutError):
        if via_tunnel:
            return False, f"The tunnel did not answer in time. The bastion may not reach {host}:{port}"
        return False, (f"No answer from {host}:{port}. The endpoint is private or blocked here; add an SSM or SSH tunnel"
                       if not record.get("endpointPublicAccess") else f"No answer from {host}:{port} (public access CIDRs or network)")
    except (ssl.SSLError, ConnectionResetError, EOFError, OSError) as error:
        if via_tunnel:
            return False, (f"The tunnel is up, but the bastion cannot reach {host}:{port}. Allow HTTPS (443) from the bastion "
                           "to the cluster security group, and check the bastion resolves the endpoint (VPC DNS)")
        return False, f"Could not reach {host}:{port}: {error}"


def test_connection(context, tunnels=None, timeout=20):
    """Check a connection step by step, the way kubectl uses it: tunnel → TLS to
    the API server → IAM authentication → what the identity may read."""
    record = next((item for item in load_connections() if item["context"] == context), None)
    if not record:
        raise ConnectionError_("No such connection")
    steps = []

    def step(name, ok, detail, required=True):
        steps.append({"step": name, "ok": ok, "detail": detail, "required": required})
        return ok

    mode = record.get("tunnel", {}).get("mode", "none")
    if mode != "none" and tunnels is not None:
        status = tunnels.status(context)
        if not step("Tunnel", status.get("state") == "up",
                    f"{mode.upper()} tunnel {status.get('state')}" + (f": {status.get('message')}" if status.get("message") else "")):
            return _test_result(steps)
    ok, detail = check_tls(record)
    if not step("Network", ok, detail):
        return _test_result(steps)
    code, out, err = _kubectl_test(context, ["get", "--raw", "/version"], timeout)
    if code:
        error = _last_line(err, "kubectl failed")
        if "Unauthorized" in error or "(401)" in error:
            error += " — signed in to AWS, but the cluster does not map this IAM identity (no EKS access entry or aws-auth entry). Use Access to grant it"
        step("Authentication", False, error)
        return _test_result(steps)
    try:
        version = json.loads(out)
    except json.JSONDecodeError:
        version = {}
    step("Authentication", True, f"Signed in with IAM; Kubernetes {version.get('gitVersion', '')}".strip())
    code, out, err = _kubectl_test(context, ["auth", "can-i", "list", "pods", "--all-namespaces"], 15)
    answer = out.strip().lower()
    if answer == "yes":
        step("Permissions", True, "Can list pods in all namespaces", required=False)
    elif answer == "no":
        step("Permissions", False, "Signed in, but may not list pods in all namespaces; the tiles will show what this identity can see. Use Access to grant a cluster-wide view policy", required=False)
    else:
        step("Permissions", False, f"Could not check permissions: {_last_line(err, 'unknown')}", required=False)
    return _test_result(steps, version)


def _test_result(steps, version=None):
    failed = next((item for item in steps if not item["ok"] and item["required"]), None)
    return {"ok": failed is None, "error": f"{failed['step']}: {failed['detail']}" if failed else "",
            "version": (version or {}).get("gitVersion", ""), "platform": (version or {}).get("platform", ""), "steps": steps}


# ---------------------------------------------------------------- tunnels ---

def tunnel_command(record):
    """Command (argv, env) that forwards 127.0.0.1:<internal> to the API endpoint."""
    tunnel = record["tunnel"]
    internal = tunnel["port"] + INTERNAL_PORT_OFFSET
    endpoint = urlparse(record["endpoint"])
    remote, remote_port = endpoint.hostname, endpoint.port or 443
    if tunnel["mode"] == "ssh":
        argv = [
            SSH_BIN, "-N", "-T",
            "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3",
            "-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={KNOWN_HOSTS_FILE}", "-o", "IdentitiesOnly=yes",
            "-i", str(ssh_key_path(record["context"])), "-p", str(tunnel["sshPort"]),
            "-L", f"127.0.0.1:{internal}:{remote}:{remote_port}",
            f"{tunnel['user']}@{tunnel['host']}",
        ]
        return argv, base_env()
    if tunnel["mode"] == "ssm":
        env = identity_env(record, session_name="kubeman-tunnel")
        parameters = json.dumps({"host": [remote], "portNumber": [str(remote_port)], "localPortNumber": [str(internal)]})
        argv = [AWS_BIN, "ssm", "start-session", "--target", tunnel["target"],
                "--document-name", "AWS-StartPortForwardingSessionToRemoteHost",
                "--parameters", parameters, "--region", record["region"]]
        return argv, env
    raise ValueError("No tunnel for this connection")


def _port_open(port, host="127.0.0.1", timeout=0.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class Relay:
    """Accept on 0.0.0.0:<port> and pipe each connection to 127.0.0.1:<target>."""

    def __init__(self, port, target, bind="0.0.0.0"):
        self.target = target
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind((bind, port))
        self.server.listen(64)
        self.closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.closed:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client):
        try:
            upstream = socket.create_connection(("127.0.0.1", self.target), timeout=10)
        except OSError:
            client.close()
            return
        upstream.settimeout(None)
        threading.Thread(target=self._pipe, args=(client, upstream), daemon=True).start()
        self._pipe(upstream, client)

    @staticmethod
    def _pipe(source, sink):
        try:
            while True:
                data = source.recv(65536)
                if not data:
                    break
                sink.sendall(data)
        except OSError:
            pass
        finally:
            for sock in (source, sink):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()

    def close(self):
        self.closed = True
        try:
            self.server.close()
        except OSError:
            pass


class Tunnel:
    def __init__(self, record):
        self.record = record
        self.key = json.dumps({k: record.get(k) for k in ("tunnel", "endpoint", "auth", "profile", "credentialId", "roleArn", "region", "updatedAt")}, sort_keys=True)
        self.process = None
        self.relay = None
        self.state = "starting"
        self.message = ""
        self.restarts = 0
        self.since = now_iso()
        self.next_start = 0.0
        self.stderr_tail = []

    @property
    def internal(self):
        return self.record["tunnel"]["port"] + INTERNAL_PORT_OFFSET

    def set_state(self, state, message=""):
        if state != self.state:
            self.since = now_iso()
        self.state, self.message = state, message

    def start(self):
        if self.relay is None:
            try:
                self.relay = Relay(self.record["tunnel"]["port"], self.internal)
            except OSError as error:
                self.set_state("error", f"Cannot listen on port {self.record['tunnel']['port']}: {error.strerror}")
                self.next_start = time.monotonic() + 10
                return
        try:
            argv, env = tunnel_command(self.record)
        except (ConnectionError_, subprocess.TimeoutExpired) as error:
            self.set_state("error", str(error) or "Could not get AWS credentials")
            self._backoff()
            return
        self.stderr_tail = []
        self.process = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True, start_new_session=True)
        threading.Thread(target=self._read_output, args=(self.process,), daemon=True).start()
        self.set_state("connecting", "")

    def _read_output(self, process):
        try:
            for line in process.stdout:
                line = line.strip()
                if line:
                    self.stderr_tail = (self.stderr_tail + [line])[-5:]
        except (OSError, ValueError):
            pass
        finally:
            process.stdout.close()

    def _backoff(self):
        self.restarts += 1
        self.next_start = time.monotonic() + min(60, 2 ** min(self.restarts, 6))

    def check(self):
        if self.process is None:
            if time.monotonic() >= self.next_start:
                self.start()
            return
        code = self.process.poll()
        if code is None:
            # Probe the local port only until it first opens: each probe through
            # SSM/SSH opens a stream to the API server. After that, ssh
            # (ServerAlive) and the SSM plugin exit when the session breaks.
            if self.state != "up" and _port_open(self.internal):
                self.restarts = 0
                self.set_state("up", "")
            return
        detail = next((line for line in reversed(self.stderr_tail) if line), "") or f"exited with code {code}"
        self.set_state("down", detail)
        self.process = None
        self._backoff()

    def stop(self):
        if self.process and self.process.poll() is None:
            try:
                os.killpg(self.process.pid, 15)
            except OSError:
                pass
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, 9)
        self.process = None
        if self.relay:
            self.relay.close()
            self.relay = None

    def status(self):
        return {"state": self.state, "message": self.message, "since": self.since, "restarts": self.restarts,
                "credentials": classify_aws_error(self.message) if self.state != "up" else "",
                "port": self.record["tunnel"]["port"], "mode": self.record["tunnel"]["mode"]}


class TunnelManager:
    """Keeps one tunnel per connection that has one, restarting with backoff."""

    def __init__(self, interval=2.0):
        self.tunnels = {}
        self.interval = interval
        self.lock = threading.Lock()
        self.running = False

    def sync(self, items):
        with self.lock:
            wanted = {item["context"]: item for item in items if item.get("tunnel", {}).get("mode", "none") != "none"}
            for context in list(self.tunnels):
                tunnel = self.tunnels[context]
                if context not in wanted or Tunnel(wanted[context]).key != tunnel.key:
                    tunnel.stop()
                    del self.tunnels[context]
            for context, record in wanted.items():
                if context not in self.tunnels:
                    tunnel = Tunnel(record)
                    self.tunnels[context] = tunnel
                    tunnel.start()

    def restart(self, contexts, items):
        """Restart these tunnels now (e.g. their credentials were replaced), skipping the backoff."""
        with self.lock:
            for context in contexts:
                tunnel = self.tunnels.pop(context, None)
                if tunnel:
                    tunnel.stop()
        self.sync(items)

    def status(self, context):
        # No lock: starting an SSM tunnel can block on AWS for a while.
        tunnel = self.tunnels.get(context)
        return tunnel.status() if tunnel else {"state": "stopped"}

    def tick(self):
        with self.lock:
            for tunnel in self.tunnels.values():
                try:
                    tunnel.check()
                except Exception as error:  # Keep supervising the others.
                    tunnel.set_state("error", str(error))

    def run_forever(self):
        self.running = True
        while self.running:
            self.tick()
            time.sleep(self.interval)

    def start_background(self):
        threading.Thread(target=self.run_forever, daemon=True).start()

    def stop_all(self):
        self.running = False
        with self.lock:
            for tunnel in self.tunnels.values():
                tunnel.stop()
            self.tunnels.clear()
