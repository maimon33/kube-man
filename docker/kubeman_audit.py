"""Audit events from the cluster service, and the S3 audit archive.

record(...)      queue one event; a background thread sends batches to the
                 identity service (POST /internal/audit on the private network).
                 If it is unreachable, events wait in ~/.kubeman/audit-outbox.jsonl.
ship_once()      upload events the archive hasn't received to S3 as one JSONL
                 object (prefix/YYYY/MM/DD/<time>-<first id>-<last id>.jsonl).
test_s3(...)     write a small test object with the given settings.
start()          start the sender and the shipper (every minute it checks
                 whether the configured interval has passed).
"""
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone

import kubeman_connections as connections

IDENTITY_URL = os.environ.get("KUBEMAN_IDENTITY_URL", "http://kubeman-bootstrap:7683").rstrip("/")
OUTBOX = connections.STATE_DIR / "audit-outbox.jsonl"
MAX_QUEUE = 5000
_queue = deque()
_lock = threading.Lock()
_wake = threading.Event()
_last_ship_try = 0.0


def record(actor, action, target="", detail=None, outcome="ok", cluster=""):
    event = {"at": int(time.time()), "actor": actor or "unknown", "action": action, "target": target, "detail": detail or None,
             "outcome": outcome, "cluster": cluster, "source": "cluster"}
    with _lock:
        if len(_queue) >= MAX_QUEUE:
            _spill([_queue.popleft()])
        _queue.append(event)
    _wake.set()


def pending():
    with _lock:
        return list(_queue)


def _call(method, path, body=None, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(IDENTITY_URL + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-KubeMan-Internal": "1"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read() or b"{}")


def _spill(events):
    try:
        connections.STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(OUTBOX, "a") as handle:
            for event in events:
                handle.write(json.dumps(event) + "\n")
    except OSError:
        pass


def _send_outbox():
    try:
        lines = OUTBOX.read_text().splitlines()
    except OSError:
        return True
    events = [json.loads(line) for line in lines if line.strip()]
    for start in range(0, len(events), 100):
        _call("POST", "/internal/audit", {"events": events[start:start + 100]})
    OUTBOX.unlink(missing_ok=True)
    return True


def flush():
    """Send what is queued; keep it in the outbox if the identity service is down."""
    with _lock:
        batch = [_queue.popleft() for _ in range(min(100, len(_queue)))]
    if not batch:
        return 0
    try:
        if OUTBOX.exists():
            _send_outbox()
        _call("POST", "/internal/audit", {"events": batch})
        return len(batch)
    except (urllib.error.URLError, OSError, ValueError):
        _spill(batch)
        return 0


def _sender():
    while True:
        _wake.wait(timeout=30)
        _wake.clear()
        while pending():
            if not flush():
                time.sleep(5)
                break
        if OUTBOX.exists():
            try:
                _send_outbox()
            except (urllib.error.URLError, OSError, ValueError):
                pass


# ------------------------------------------------------------- S3 archive ---

def _s3_env(settings):
    region = settings.get("region") or os.environ.get("AWS_REGION") or "us-east-1"
    if settings.get("credentialId"):
        if not connections.get_credset(settings["credentialId"]):
            raise connections.ConnectionError_("The saved credentials chosen for the S3 archive no longer exist")
        env = connections._credset_env(settings["credentialId"], region)
    else:
        env = {**os.environ, "AWS_REGION": region, "AWS_DEFAULT_REGION": region}
    return env, region


def _put(settings, key, text):
    env, region = _s3_env(settings)
    command = [connections.AWS_BIN, "s3", "cp", "-", f"s3://{settings['bucket']}/{key}", "--region", region,
               "--sse", "AES256", "--content-type", "application/x-ndjson", "--only-show-errors"]
    result = subprocess.run(command, input=text, capture_output=True, text=True, env=env, timeout=120)
    if result.returncode:
        lines = [line for line in (result.stderr or result.stdout).splitlines() if line.strip()]
        raise connections.ConnectionError_(lines[-1] if lines else "Upload failed")


def ship_once(force=False):
    """Upload pending events if the archive is on and its interval has passed."""
    global _last_ship_try
    data = _call("GET", "/internal/audit/pending?limit=5000", timeout=20)
    s3, status, events = data["s3"], data["status"], data["events"]
    if not s3.get("enabled") or not s3.get("bucket"):
        return {"shipped": 0, "reason": "disabled"}
    due = time.time() - max(status.get("lastAttemptAt") or 0, _last_ship_try) >= s3.get("intervalMinutes", 15) * 60
    if not events or not (due or force or len(events) >= 5000):
        return {"shipped": 0, "reason": "not due" if events else "nothing new"}
    _last_ship_try = time.time()
    first, last = events[0]["id"], events[-1]["id"]
    now = datetime.now(timezone.utc)
    key = f"{s3.get('prefix', '')}{now:%Y/%m/%d}/{now:%Y%m%dT%H%M%SZ}-{first:010d}-{last:010d}.jsonl"
    text = "".join(json.dumps(event) + "\n" for event in events)
    try:
        _put(s3, key, text)
    except (connections.ConnectionError_, subprocess.TimeoutExpired, OSError) as error:
        _call("POST", "/internal/audit/shipped", {"error": str(error) or "Upload timed out"})
        return {"shipped": 0, "error": str(error)}
    _call("POST", "/internal/audit/shipped", {"lastId": last, "count": len(events), "object": f"s3://{s3['bucket']}/{key}"})
    return {"shipped": len(events), "object": f"s3://{s3['bucket']}/{key}"}


def test_s3(payload):
    settings = {key: str(payload.get(key, "")).strip() for key in ("bucket", "prefix", "region", "credentialId")}
    if not settings["bucket"]:
        raise connections.ConnectionError_("Enter a bucket")
    prefix = settings["prefix"].lstrip("/")
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    key = f"{prefix}_kubeman-write-test.json"
    try:
        _put(settings, key, json.dumps({"kubeman": "audit archive write test", "at": datetime.now(timezone.utc).isoformat()}) + "\n")
    except subprocess.TimeoutExpired:
        raise connections.ConnectionError_("S3 did not answer in time") from None
    return {"ok": True, "object": f"s3://{settings['bucket']}/{key}"}


def _shipper():
    while True:
        time.sleep(60)
        try:
            ship_once()
        except (urllib.error.URLError, OSError, ValueError, KeyError):
            pass


def start():
    threading.Thread(target=_sender, daemon=True).start()
    threading.Thread(target=_shipper, daemon=True).start()
