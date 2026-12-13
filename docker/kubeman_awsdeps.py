"""Check the AWS dependencies the resource flow found, as seen from the EKS
cluster: only resources its workloads reference, only in the cluster's own
account and region, read with the connection's identity (Describe/Get calls
only — never secret values or queue messages).

  verify(context, namespace, hide_system)
      -> {"results": {flow node id: {state, status, summary, facts, sameVpc,
                                       issues, consoleUrl}}, ...}

state: found | missing | outside (other account/region: not checked) |
       denied (the identity may not describe it) | error | unchecked
"""
import concurrent.futures
import re
import subprocess
import threading
import time
from datetime import datetime, timezone

import kubeman_connections as connections
import kubeman_k8s as k8s

CACHE_SECONDS = 120
_cache = {}
_lock = threading.Lock()

NOT_FOUND = ("NotFound", "NoSuchBucket", "NonExistentQueue", "QueueDoesNotExist", "does not exist", "not found",
             "ResourceNotFound", "DBInstanceNotFound", "DBClusterNotFound", "DBProxyNotFound", "CacheClusterNotFound",
             "ReplicationGroupNotFoundFault", "ServerlessCacheNotFoundFault", "ClusterNotFoundFault")
DENIED = ("AccessDenied", "not authorized", "UnauthorizedOperation", "AuthorizationError", "Forbidden")
ARN = re.compile(r"arn:aws[\w-]*:[a-z0-9-]+:([a-z0-9-]*):(\d{12})?:")
HOST_REGION = re.compile(r"\.([a-z]{2}(?:-[a-z]+)+-\d)\.(?:rds|docdb|es|kafka|memorydb)\.amazonaws\.com")
SQS_URL = re.compile(r"https?://(?:sqs\.([a-z0-9-]+)|([a-z0-9-]+)\.queue)\.amazonaws\.com/(\d{12})/")


def _location(evidence, cluster_region, cluster_account):
    """(region, account) a reference points at; the cluster's when it doesn't say."""
    match = ARN.search(evidence)
    if match:
        return match.group(1) or cluster_region, match.group(2) or cluster_account
    match = SQS_URL.search(evidence)
    if match:
        return match.group(1) or match.group(2), match.group(3)
    match = HOST_REGION.search(evidence)
    if match:
        return match.group(1), cluster_account
    return cluster_region, cluster_account


def _console(service, region, path):
    return f"https://{region}.console.aws.amazon.com/{service}/home?region={region}#{path}"


class _Lookup:
    def __init__(self, env, region, vpc_id):
        self.env, self.region, self.vpc_id = env, region, vpc_id

    def call(self, *args):
        return connections.aws(self.env, *args, "--region", self.region, timeout=25)

    def vpc(self, value):
        return None if not value or not self.vpc_id else value == self.vpc_id


def _rds(look, name, evidence):
    if ".proxy-" in evidence:
        proxy = look.call("rds", "describe-db-proxies", "--db-proxy-name", name)["DBProxies"][0]
        return {"status": proxy.get("Status", ""), "summary": f"{proxy.get('Status', '')} · RDS Proxy ({proxy.get('EngineFamily', '')})",
                "facts": [["Engine family", proxy.get("EngineFamily", "")], ["Endpoint", proxy.get("Endpoint", "")]],
                "sameVpc": look.vpc(proxy.get("VpcId")), "consoleUrl": _console("rds", look.region, f"proxy:id={name}")}
    if ".cluster-" in evidence:
        cluster = look.call("rds", "describe-db-clusters", "--db-cluster-identifier", name)["DBClusters"][0]
        vpc = None
        if cluster.get("DBSubnetGroup"):
            try:
                vpc = look.call("rds", "describe-db-subnet-groups", "--db-subnet-group-name", cluster["DBSubnetGroup"])["DBSubnetGroups"][0].get("VpcId")
            except (connections.ConnectionError_, IndexError, KeyError):
                vpc = None
        members = cluster.get("DBClusterMembers") or []
        return {"status": cluster.get("Status", ""), "summary": f"{cluster.get('Status', '')} · {cluster.get('Engine', '')} {cluster.get('EngineVersion', '')}",
                "facts": [["Engine", f"{cluster.get('Engine', '')} {cluster.get('EngineVersion', '')}"],
                          ["Instances", f"{len(members)} ({sum(1 for m in members if m.get('IsClusterWriter'))} writer)"],
                          ["Multi-AZ", "yes" if cluster.get("MultiAZ") else "no"], ["Encrypted", "yes" if cluster.get("StorageEncrypted") else "no"],
                          ["Deletion protection", "yes" if cluster.get("DeletionProtection") else "no"],
                          ["Backup retention", f"{cluster.get('BackupRetentionPeriod', 0)} days"]],
                "sameVpc": look.vpc(vpc), "consoleUrl": _console("rds", look.region, f"database:id={name};is-cluster=true")}
    db = look.call("rds", "describe-db-instances", "--db-instance-identifier", name)["DBInstances"][0]
    storage = f"{db.get('AllocatedStorage', '?')} GiB {db.get('StorageType', '')}"
    return {"status": db.get("DBInstanceStatus", ""), "summary": f"{db.get('DBInstanceStatus', '')} · {db.get('Engine', '')} {db.get('EngineVersion', '')} · {db.get('DBInstanceClass', '')}",
            "facts": [["Engine", f"{db.get('Engine', '')} {db.get('EngineVersion', '')}"], ["Class", db.get("DBInstanceClass", "")], ["Storage", storage],
                      ["Multi-AZ", "yes" if db.get("MultiAZ") else "no"], ["Publicly accessible", "yes" if db.get("PubliclyAccessible") else "no"],
                      ["Encrypted", "yes" if db.get("StorageEncrypted") else "no"], ["Backup retention", f"{db.get('BackupRetentionPeriod', 0)} days"]],
            "sameVpc": look.vpc((db.get("DBSubnetGroup") or {}).get("VpcId")), "consoleUrl": _console("rds", look.region, f"database:id={name}"),
            "issues": [["warning", "Publicly accessible from the internet"]] if db.get("PubliclyAccessible") else []}


def _docdb(look, name, evidence):
    cluster = look.call("docdb", "describe-db-clusters", "--db-cluster-identifier", name)["DBClusters"][0]
    return {"status": cluster.get("Status", ""), "summary": f"{cluster.get('Status', '')} · docdb {cluster.get('EngineVersion', '')}",
            "facts": [["Engine version", cluster.get("EngineVersion", "")], ["Instances", str(len(cluster.get("DBClusterMembers") or []))]],
            "sameVpc": None, "consoleUrl": _console("docdb", look.region, f"cluster-details/{name}")}


def _elasticache(look, name, evidence):
    if ".serverless." in evidence:
        cache = look.call("elasticache", "describe-serverless-caches", "--serverless-cache-name", name)["ServerlessCaches"][0]
        return {"status": cache.get("Status", ""), "summary": f"{cache.get('Status', '')} · serverless {cache.get('Engine', '')} {cache.get('FullEngineVersion', '')}",
                "facts": [["Engine", f"{cache.get('Engine', '')} {cache.get('FullEngineVersion', '')}"]], "sameVpc": None,
                "consoleUrl": _console("elasticache", look.region, f"/serverless-caches/{name}")}
    try:
        group = look.call("elasticache", "describe-replication-groups", "--replication-group-id", name)["ReplicationGroups"][0]
        member = (group.get("MemberClusters") or [None])[0]
        status, node_type = group.get("Status", ""), group.get("CacheNodeType", "")
        facts = [["Node type", node_type], ["Shards", str(len(group.get("NodeGroups") or []))], ["Cluster mode", group.get("ClusterMode", "") or ("enabled" if group.get("ClusterEnabled") else "disabled")],
                 ["Encryption in transit", "yes" if group.get("TransitEncryptionEnabled") else "no"], ["Automatic failover", group.get("AutomaticFailover", "")]]
    except connections.ConnectionError_ as error:
        if not any(marker in str(error) for marker in NOT_FOUND):
            raise
        member, status, node_type, facts = name, "", "", []
    cluster = look.call("elasticache", "describe-cache-clusters", "--cache-cluster-id", member)["CacheClusters"][0] if member else {}
    engine = f"{cluster.get('Engine', '')} {cluster.get('EngineVersion', '')}".strip()
    vpc = None
    if cluster.get("CacheSubnetGroupName"):
        try:
            vpc = look.call("elasticache", "describe-cache-subnet-groups", "--cache-subnet-group-name", cluster["CacheSubnetGroupName"])["CacheSubnetGroups"][0].get("VpcId")
        except (connections.ConnectionError_, IndexError, KeyError):
            vpc = None
    status = status or cluster.get("CacheClusterStatus", "")
    return {"status": status, "summary": f"{status} · {engine} · {node_type or cluster.get('CacheNodeType', '')}",
            "facts": [["Engine", engine], *facts] if facts else [["Engine", engine], ["Node type", cluster.get("CacheNodeType", "")], ["Nodes", str(cluster.get("NumCacheNodes", ""))]],
            "sameVpc": look.vpc(vpc), "consoleUrl": _console("elasticache", look.region, f"/redis/{name}")}


def _memorydb(look, name, evidence):
    cluster = look.call("memorydb", "describe-clusters", "--cluster-name", name)["Clusters"][0]
    return {"status": cluster.get("Status", ""), "summary": f"{cluster.get('Status', '')} · {cluster.get('NodeType', '')} · {cluster.get('NumberOfShards', '?')} shards",
            "facts": [["Engine", f"{cluster.get('Engine', 'redis')} {cluster.get('EngineVersion', '')}"], ["Node type", cluster.get("NodeType", "")]],
            "sameVpc": None, "consoleUrl": _console("memorydb", look.region, f"/clusters/{name}")}


def _sqs(look, name, evidence, account):
    args = ["--queue-owner-aws-account-id", account] if account else []
    url = look.call("sqs", "get-queue-url", "--queue-name", name, *args)["QueueUrl"]
    attrs = look.call("sqs", "get-queue-attributes", "--queue-url", url, "--attribute-names", "All")["Attributes"]
    visible, inflight, delayed = (int(attrs.get(key, 0)) for key in ("ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible", "ApproximateNumberOfMessagesDelayed"))
    dlq = re.search(r'"deadLetterTargetArn":"[^"]*:([^:"]+)"', attrs.get("RedrivePolicy", "").replace(" ", ""))
    issues = []
    if visible >= 1000:
        issues.append(["warning", f"{visible:,} messages waiting"])
    if name.endswith(("-dlq", "-DLQ", "_dlq", "-deadletter")) and visible:
        issues.append(["warning", f"Dead-letter queue holds {visible:,} messages"])
    return {"status": "available", "summary": f"{visible:,} waiting · {inflight:,} in flight{' · FIFO' if name.endswith('.fifo') else ''}",
            "facts": [["Waiting", f"{visible:,}"], ["In flight", f"{inflight:,}"], ["Delayed", f"{delayed:,}"],
                      ["Retention", f"{int(attrs.get('MessageRetentionPeriod', 0)) // 3600} h"], ["Visibility timeout", f"{attrs.get('VisibilityTimeout', '?')} s"],
                      ["Dead-letter queue", dlq.group(1) if dlq else "none"], ["Encryption", "KMS" if attrs.get("KmsMasterKeyId") else "SSE-SQS" if attrs.get("SqsManagedSseEnabled") == "true" else "none"]],
            "metrics": {"waiting": visible, "inFlight": inflight, "delayed": delayed}, "sameVpc": None, "issues": issues,
            "consoleUrl": f"https://{look.region}.console.aws.amazon.com/sqs/v3/home?region={look.region}#/queues/{url.replace(':', '%3A').replace('/', '%2F')}"}


def _sns(look, name, evidence, account):
    arn = re.search(r"arn:aws[\w-]*:sns:[a-z0-9-]+:\d{12}:[A-Za-z0-9_.-]+", evidence).group(0)
    attrs = look.call("sns", "get-topic-attributes", "--topic-arn", arn)["Attributes"]
    return {"status": "available", "summary": f"{attrs.get('SubscriptionsConfirmed', '0')} subscriptions",
            "facts": [["Subscriptions", attrs.get("SubscriptionsConfirmed", "0")], ["Pending", attrs.get("SubscriptionsPending", "0")]],
            "sameVpc": None, "consoleUrl": _console("sns", look.region, f"/topic/{arn}")}


def _dynamodb(look, name, evidence, account):
    table = look.call("dynamodb", "describe-table", "--table-name", name)["Table"]
    billing = (table.get("BillingModeSummary") or {}).get("BillingMode", "PROVISIONED")
    return {"status": table.get("TableStatus", ""), "summary": f"{table.get('TableStatus', '').lower()} · {table.get('ItemCount', 0):,} items · {billing.lower().replace('_', ' ')}",
            "facts": [["Items (approx.)", f"{table.get('ItemCount', 0):,}"], ["Size", f"{(table.get('TableSizeBytes') or 0) / 1048576:.1f} MiB"], ["Billing", billing],
                      ["Indexes", str(len(table.get("GlobalSecondaryIndexes") or []))], ["Stream", "on" if (table.get("StreamSpecification") or {}).get("StreamEnabled") else "off"],
                      ["Deletion protection", "yes" if table.get("DeletionProtectionEnabled") else "no"]],
            "sameVpc": None, "consoleUrl": _console("dynamodbv2", look.region, f"table?name={name}")}


def _s3(look, name, evidence, account):
    location = look.call("s3api", "get-bucket-location", "--bucket", name).get("LocationConstraint") or "us-east-1"
    issues = [] if location == look.region else [["info", f"Bucket is in {location}, the cluster in {look.region} (cross-region traffic)"]]
    return {"status": "available", "summary": f"bucket in {location}", "facts": [["Region", location]], "sameVpc": None, "issues": issues,
            "consoleUrl": f"https://s3.console.aws.amazon.com/s3/buckets/{name}?region={location}"}


def _opensearch(look, name, evidence, account):
    domain = look.call("opensearch", "describe-domain", "--domain-name", name)["DomainStatus"]
    config = domain.get("ClusterConfig") or {}
    return {"status": "processing" if domain.get("Processing") else "active",
            "summary": f"{domain.get('EngineVersion', '')} · {config.get('InstanceCount', '?')}× {config.get('InstanceType', '')}",
            "facts": [["Version", domain.get("EngineVersion", "")], ["Data nodes", f"{config.get('InstanceCount', '?')}× {config.get('InstanceType', '')}"]],
            "sameVpc": look.vpc((domain.get("VPCOptions") or {}).get("VPCId")), "consoleUrl": _console("aos", look.region, f"opensearch/domains/{name}")}


def _msk(look, name, evidence, account):
    clusters = look.call("kafka", "list-clusters-v2", "--cluster-name-filter", name).get("ClusterInfoList") or []
    cluster = next((c for c in clusters if c.get("ClusterName") == name), None)
    if not cluster:
        raise connections.ConnectionError_("ClusterNotFound")
    return {"status": cluster.get("State", ""), "summary": f"{cluster.get('State', '').lower()} · {cluster.get('ClusterType', '').lower()}",
            "facts": [["Type", cluster.get("ClusterType", "")]], "sameVpc": None, "consoleUrl": _console("msk", look.region, "/clusters")}


def _secret(look, name, evidence, account):
    secret = look.call("secretsmanager", "describe-secret", "--secret-id", name)
    return {"status": "available", "summary": f"rotation {'on' if secret.get('RotationEnabled') else 'off'}",
            "facts": [["Rotation", "on" if secret.get("RotationEnabled") else "off"], ["Last changed", str(secret.get("LastChangedDate", "—"))],
                      ["Last accessed", str(secret.get("LastAccessedDate", "—"))]],
            "sameVpc": None, "consoleUrl": _console("secretsmanager", look.region, f"/secret?name={name}")}


def _kinesis(look, name, evidence, account):
    stream = look.call("kinesis", "describe-stream-summary", "--stream-name", name)["StreamDescriptionSummary"]
    return {"status": stream.get("StreamStatus", ""), "summary": f"{stream.get('StreamStatus', '').lower()} · {stream.get('OpenShardCount', '?')} shards",
            "facts": [["Shards", str(stream.get("OpenShardCount", "?"))], ["Mode", (stream.get("StreamModeDetails") or {}).get("StreamMode", "")]],
            "sameVpc": None, "consoleUrl": _console("kinesis", look.region, f"/streams/details/{name}")}


def _lambda(look, name, evidence, account):
    fn = look.call("lambda", "get-function-configuration", "--function-name", name)
    return {"status": fn.get("State", ""), "summary": f"{fn.get('State', '').lower()} · {fn.get('Runtime', 'container')}",
            "facts": [["Runtime", fn.get("Runtime", "container image")], ["Memory", f"{fn.get('MemorySize', '?')} MB"], ["Last update", fn.get("LastUpdateStatus", "")]],
            "sameVpc": look.vpc((fn.get("VpcConfig") or {}).get("VpcId")), "consoleUrl": _console("lambda", look.region, f"/functions/{name}")}


def _eventbridge(look, name, evidence, account):
    look.call("events", "describe-event-bus", "--name", name)
    return {"status": "available", "summary": "event bus", "facts": [], "sameVpc": None, "consoleUrl": _console("events", look.region, f"eventbus/{name}")}


CHECKS = {"RDS": _rds, "DocumentDB": _docdb, "ElastiCache": _elasticache, "MemoryDB": _memorydb}
CHECKS_ACCOUNT = {"SQS": _sqs, "SNS": _sns, "DynamoDB": _dynamodb, "S3": _s3, "OpenSearch": _opensearch, "MSK": _msk,
                  "Secrets Manager": _secret, "Kinesis": _kinesis, "Lambda": _lambda, "EventBridge": _eventbridge}


def check(look_env, record, dep_type, name, evidence):
    region, account = _location(evidence, record["region"], record.get("accountId", ""))
    if dep_type == "S3":
        region = record["region"]  # bucket names are global; the call reports its region
    if account and record.get("accountId") and account != record["accountId"]:
        return {"state": "outside", "summary": f"account {account} — not checked", "facts": [["Account", account]], "issues": []}
    if region != record["region"]:
        return {"state": "outside", "summary": f"{region} — not checked", "facts": [["Region", region]],
                "issues": [["info", f"In {region}, the cluster runs in {record['region']} (cross-region)"]]}
    look = _Lookup(look_env, region, record.get("vpcId", ""))
    try:
        if dep_type in CHECKS:
            result = CHECKS[dep_type](look, name, evidence)
        elif dep_type in CHECKS_ACCOUNT:
            result = CHECKS_ACCOUNT[dep_type](look, name, evidence, account)
        else:
            return {"state": "unchecked", "summary": "", "facts": [], "issues": []}
    except connections.ConnectionError_ as error:
        text = str(error)
        if any(marker in text for marker in DENIED):
            return {"state": "denied", "summary": "not allowed to describe", "facts": [], "issues": [["info", f"The connection's identity can't describe this ({text[:160]})"]]}
        if any(marker in text for marker in NOT_FOUND):
            return {"state": "missing", "summary": f"not found in {record.get('accountId', '')} / {region}", "facts": [],
                    "issues": [["error", f"No {dep_type} named “{name}” in the cluster's account and region"]]}
        return {"state": "error", "summary": "lookup failed", "facts": [], "issues": [["info", text[:200]]]}
    except (IndexError, KeyError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return {"state": "error", "summary": "unexpected answer from AWS", "facts": [], "issues": []}
    result.setdefault("issues", [])
    if result.get("sameVpc") is False:
        result["issues"].append(["warning", "In a different VPC than the cluster: needs peering, Transit Gateway or a public endpoint"])
    status = str(result.get("status", "")).lower()
    if status and status not in ("available", "active", "creating", "backing-up", "modifying"):
        result["issues"].append(["error" if status in ("stopped", "failed", "deleting", "inaccessible-encryption-credentials", "incompatible-network") else "warning",
                                 f"Status: {result.get('status')}"])
    return {"state": "found", **result}


def verify(context, namespace="", hide_system=True):
    k8s._connection(context)
    record = next(item for item in connections.load_connections() if item["context"] == context)
    graph = k8s.flow(context, namespace, "all", hide_system)
    deps = [node for node in graph["nodes"] if node["role"] == "external" and node["type"] != "External"]
    env = connections.identity_env(record, session_name="kubeman-deps")
    now = time.monotonic()
    results, todo = {}, []
    with _lock:
        for node in deps:
            hit = _cache.get((context, node["id"]))
            if hit and now - hit[0] < CACHE_SECONDS:
                results[node["id"]] = hit[1]
            else:
                todo.append(node)
    if todo:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(todo))) as pool:
            found = dict(zip([node["id"] for node in todo], pool.map(lambda node: check(env, record, node["type"], node["name"], node.get("detail", "")), todo)))
        with _lock:
            for node_id, result in found.items():
                _cache[(context, node_id)] = (time.monotonic(), result)
        results.update(found)
    return {"context": context, "accountId": record.get("accountId", ""), "region": record["region"], "vpcId": record.get("vpcId", ""),
            "results": results, "checkedAt": datetime.now(timezone.utc).isoformat()}
