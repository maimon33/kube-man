#!/usr/bin/env python3
"""Stand-in for the AWS CLI used by tests/test_connections.py.

Behaves like the few `aws` calls KubeMan makes. Credentials are checked the way
the CLI resolves them (explicit --profile, then env keys, then AWS_PROFILE).
Every call is appended to $FAKE_AWS_LOG as JSON.
"""
import configparser
import json
from pathlib import Path
import os
import socket
import sys
import threading

BAD_KEY = "AKIABADBADBADBAD0000"
EXPIRED_KEY = "ASIAEXPIREDEXPIRED01"


def check_key(key):
    if key == BAD_KEY:
        fail("The security token included in the request is invalid.")
    if key == EXPIRED_KEY:
        print("\nAn error occurred (ExpiredToken) when calling the GetCallerIdentity operation: The security token included in the request is expired", file=sys.stderr)
        sys.exit(254)


def fail(message, code=254):
    print(f"\nAn error occurred (UnrecognizedClientException): {message}", file=sys.stderr)
    sys.exit(code)


def option(args, name, default=None):
    return args[args.index(name) + 1] if name in args else default


def resolve_identity(args):
    profile = option(args, "--profile")
    if profile is None and os.environ.get("AWS_ACCESS_KEY_ID"):
        key = os.environ["AWS_ACCESS_KEY_ID"]
        check_key(key)
        return f"keys:{key}"
    profile = profile or os.environ.get("AWS_PROFILE") or "default"
    credentials_file = os.environ.get("AWS_SHARED_CREDENTIALS_FILE")
    if credentials_file:
        parser = configparser.RawConfigParser()
        parser.read(credentials_file)
        if parser.has_section(profile):
            key = parser.get(profile, "aws_access_key_id")
            if words_command() != "eks get-token":  # get-token only presigns, like the real CLI
                check_key(key)
            return f"file:{profile}:{key}"
    if profile in ("default", "ops", "maimon"):
        return f"profile:{profile}"
    fail(f"The config profile ({profile}) could not be found")


def forward(listen_port, host, port):
    """What session-manager-plugin does: listen on localhost and forward."""
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", listen_port))
    server.listen(16)
    print(f"Port {listen_port} opened for sessionId kubeman-test.", flush=True)
    print("Waiting for connections...", flush=True)

    def pipe(a, b):
        try:
            while data := a.recv(65536):
                b.sendall(data)
        except OSError:
            pass
        finally:
            a.close()
            b.close()

    while True:
        client, _ = server.accept()
        try:
            upstream = socket.create_connection((host, port), timeout=5)
            upstream.settimeout(None)
        except OSError:  # Like the real plugin: the stream fails, the session stays.
            client.close()
            continue
        threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
        threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()


def words_command():
    flags, words, skip = {"--no-cli-pager"}, [], False
    for arg in sys.argv[1:]:
        if skip:
            skip = False
        elif arg.startswith("--"):
            skip = arg not in flags
        else:
            words.append(arg)
    return " ".join(words[:2])


def main():
    args = sys.argv[1:]
    log = os.environ.get("FAKE_AWS_LOG")
    if log:
        with open(log, "a") as handle:
            handle.write(json.dumps({"args": args, "profile": os.environ.get("AWS_PROFILE"),
                                     "credentialsFile": os.environ.get("AWS_SHARED_CREDENTIALS_FILE"),
                                     "accessKey": os.environ.get("AWS_ACCESS_KEY_ID")}) + "\n")
    flags = {"--no-cli-pager"}
    words, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg.startswith("--"):
            skip = arg not in flags
        else:
            words.append(arg)
    identity = resolve_identity(args)
    region = option(args, "--region") or os.environ.get("AWS_REGION") or "us-east-1"
    command = " ".join(words[:2])
    if command == "sts get-caller-identity":
        print(json.dumps({"Account": "123456789012", "Arn": f"arn:aws:iam::123456789012:user/{identity.split(':')[0]}", "UserId": "X"}))
    elif command == "sts assume-role":
        print(json.dumps({"Credentials": {"AccessKeyId": "ASIAASSUMEDROLE00001", "SecretAccessKey": "assumedsecretassumedsecret", "SessionToken": "assumed-token"}}))
    elif command == "eks describe-cluster":
        name = option(args, "--name")
        if name == "missing":
            fail("No cluster found for name: missing.", 254)
        print(json.dumps({"cluster": {
            "name": name, "arn": f"arn:aws:eks:{region}:123456789012:cluster/{name}",
            "endpoint": os.environ.get("FAKE_EKS_ENDPOINT", f"https://ABC123.gr7.{region}.eks.amazonaws.com"),
            "certificateAuthority": {"data": os.environ.get("FAKE_EKS_CA", "Q0FEQVRB")},
            "status": "ACTIVE", "version": "1.31",
            "resourcesVpcConfig": {"endpointPublicAccess": False, "endpointPrivateAccess": True, "vpcId": "vpc-cluster"},
            "accessConfig": {"authenticationMode": os.environ.get("FAKE_EKS_AUTH_MODE", "API_AND_CONFIG_MAP")},
        }}))
    elif command in ("eks list-access-entries", "eks create-access-entry", "eks associate-access-policy", "eks list-associated-access-policies"):
        state_file = os.environ.get("FAKE_EKS_ACCESS_FILE")
        state = json.load(open(state_file)) if state_file and os.path.exists(state_file) else {"entries": {}}
        principal = option(args, "--principal-arn")
        if command == "eks list-access-entries":
            print(json.dumps({"accessEntries": sorted(state["entries"])}))
        elif command == "eks list-associated-access-policies":
            print(json.dumps({"associatedAccessPolicies": state["entries"].get(principal, [])}))
        else:
            if os.environ.get("FAKE_EKS_ACCESS_DENIED") and identity == os.environ["FAKE_EKS_ACCESS_DENIED"]:
                print(f"\nAn error occurred (AccessDeniedException) when calling the CreateAccessEntry operation: not authorized", file=sys.stderr)
                sys.exit(254)
            if command == "eks create-access-entry":
                if principal in state["entries"]:
                    print("\nAn error occurred (ResourceInUseException) when calling the CreateAccessEntry operation: The specified access entry resource is already in use on this cluster.", file=sys.stderr)
                    sys.exit(254)
                state["entries"][principal] = []
            else:
                state["entries"].setdefault(principal, []).append(
                    {"policyArn": option(args, "--policy-arn"), "accessScope": {"type": option(args, "--access-scope").split("=")[1]}})
            json.dump(state, open(state_file, "w"))
            print("{}")
    elif command == "iam get-role":
        name = option(args, "--role-name")
        if os.environ.get("FAKE_IAM_DENIED"):
            fail("User is not authorized to perform: iam:GetRole")
        print(json.dumps({"Role": {"Arn": f"arn:aws:iam::123456789012:role/team/{name}", "RoleName": name}}))
    elif command == "eks get-token":
        cluster = option(args, "--cluster-name")
        role = option(args, "--role-arn", "")
        token = f"k8s-aws-v1.{cluster}.{identity}.{role}".replace("/", "_")
        print(json.dumps({"kind": "ExecCredential", "apiVersion": "client.authentication.k8s.io/v1beta1", "spec": {},
                          "status": {"expirationTimestamp": "2099-01-01T00:00:00Z", "token": token}}))
    elif command == "ec2 describe-instances":
        if "Name=instance-state-name,Values=running" not in args:
            fail("expected a running-state filter", 2)
        def instance(iid, vpc, name=None, ip="10.0.0.1"):
            item = {"InstanceId": iid, "VpcId": vpc, "PrivateIpAddress": ip, "InstanceType": "t3.micro",
                    "Placement": {"AvailabilityZone": region + "a"}, "PlatformDetails": "Linux/UNIX"}
            if name:
                item["Tags"] = [{"Key": "Name", "Value": name}, {"Key": "env", "Value": "prod"}]
            return item
        print(json.dumps({"Reservations": [
            {"Instances": [instance("i-0000000000000000a", "vpc-other", "other-vpc-box", "172.31.0.5")]},
            {"Instances": [instance("i-0000000000000000b", "vpc-cluster", "eks-node", "10.0.4.21"),
                           instance("i-0000000000000000c", "vpc-cluster", "bastion", "10.0.1.20")]},
            {"Instances": [instance("i-0000000000000000d", "vpc-cluster", None, "10.0.2.9")]},
        ]}))
    elif command == "ssm describe-instance-information":
        if os.environ.get("FAKE_SSM_DENIED"):
            fail("User is not authorized to perform: ssm:DescribeInstanceInformation")
        print(json.dumps({"InstanceInformationList": [
            {"InstanceId": "i-0000000000000000a", "PingStatus": "Online"},
            {"InstanceId": "i-0000000000000000c", "PingStatus": "Online"},
            {"InstanceId": "i-0000000000000000d", "PingStatus": "ConnectionLost"},
        ]}))
    elif command == "ssm start-session":
        parameters = json.loads(option(args, "--parameters"))
        if option(args, "--document-name") != "AWS-StartPortForwardingSessionToRemoteHost":
            fail("unexpected document")
        target_host = os.environ.get("FAKE_SSM_FORWARD_TO", parameters["host"][0])
        forward(int(parameters["localPortNumber"][0]), target_host, int(parameters["portNumber"][0]))
    elif command == "rds describe-db-clusters":
        if option(args, "--db-cluster-identifier") != "payments-db":
            fail("An error occurred (DBClusterNotFoundFault) when calling the DescribeDBClusters operation: DBCluster not found")
        print(json.dumps({"DBClusters": [{"Status": "available", "Engine": "aurora-postgresql", "EngineVersion": "15.4", "MultiAZ": True,
                                          "StorageEncrypted": True, "DBSubnetGroup": "db-subnets", "BackupRetentionPeriod": 7,
                                          "DBClusterMembers": [{"IsClusterWriter": True}, {"IsClusterWriter": False}]}]}))
    elif command == "rds describe-db-subnet-groups":
        print(json.dumps({"DBSubnetGroups": [{"VpcId": "vpc-cluster"}]}))
    elif command == "rds describe-db-instances":
        if option(args, "--db-instance-identifier") != "legacy":
            fail("An error occurred (DBInstanceNotFound) when calling the DescribeDBInstances operation: DBInstance not found")
        print(json.dumps({"DBInstances": [{"DBInstanceStatus": "stopped", "Engine": "mysql", "EngineVersion": "8.0.35", "DBInstanceClass": "db.t3.medium",
                                           "AllocatedStorage": 100, "StorageType": "gp3", "PubliclyAccessible": True, "DBSubnetGroup": {"VpcId": "vpc-legacy"}}]}))
    elif command == "sqs get-queue-url":
        print(json.dumps({"QueueUrl": f"https://sqs.{region}.amazonaws.com/123456789012/{option(args, '--queue-name')}"}))
    elif command == "sqs get-queue-attributes":
        print(json.dumps({"Attributes": {"ApproximateNumberOfMessages": "1520", "ApproximateNumberOfMessagesNotVisible": "12",
                                         "ApproximateNumberOfMessagesDelayed": "0", "MessageRetentionPeriod": "345600", "VisibilityTimeout": "30",
                                         "SqsManagedSseEnabled": "true",
                                         "RedrivePolicy": "{\"deadLetterTargetArn\":\"arn:aws:sqs:eu-central-1:123456789012:payment-events-dlq\",\"maxReceiveCount\":5}"}}))
    elif command == "elasticache describe-replication-groups":
        print(json.dumps({"ReplicationGroups": [{"Status": "available", "CacheNodeType": "cache.r7g.large", "MemberClusters": ["sessions-001"],
                                                 "NodeGroups": [{}], "ClusterEnabled": False, "TransitEncryptionEnabled": True, "AutomaticFailover": "enabled"}]}))
    elif command == "elasticache describe-cache-clusters":
        print(json.dumps({"CacheClusters": [{"Engine": "redis", "EngineVersion": "7.1", "CacheSubnetGroupName": "cache-subnets", "CacheNodeType": "cache.r7g.large"}]}))
    elif command == "elasticache describe-cache-subnet-groups":
        print(json.dumps({"CacheSubnetGroups": [{"VpcId": "vpc-cluster"}]}))
    elif command == "dynamodb describe-table":
        fail("An error occurred (AccessDeniedException) when calling the DescribeTable operation: User is not authorized to perform: dynamodb:DescribeTable")
    elif command == "s3api get-bucket-location":
        if option(args, "--bucket") == "missing-bucket":
            fail("An error occurred (NoSuchBucket) when calling the GetBucketLocation operation: The specified bucket does not exist")
        print(json.dumps({"LocationConstraint": "us-west-2"}))
    elif command == "s3 cp":
        destination = next(arg for arg in args if arg.startswith("s3://"))
        bucket, _, key = destination[5:].partition("/")
        if bucket == "denied-bucket":
            fail("upload failed: - to s3://denied-bucket/x An error occurred (AccessDenied) when calling the PutObject operation: Access Denied", 1)
        target = Path(os.environ["FAKE_S3_DIR"]) / bucket / key
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(sys.stdin.read())
    else:
        fail(f"fake aws does not implement: {' '.join(args)}", 2)


if __name__ == "__main__":
    main()
